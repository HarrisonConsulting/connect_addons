"""Ordinary calls place when the line is enabled, the callback is ready, the person holds the line,
and exactly one approved SIP phone is the handset. Calling turned on is a separate lock.

The account check passes by the stand-in of live_carrier, which a test lifts to try the real rule.
A call to another number dials as soon as the SIP phone answers.
"""
import re
from itertools import product
from contextlib import nullcontext
from unittest.mock import patch

from odoo.exceptions import UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools.misc import file_open

from ..tools import wire, words
from ..tools.client import ProviderError
from ..tools.dial_policy import DEFAULT_RING
from ..tools.policy import child_ids, digest, xml
from .fake_carrier import FakeCarrier
from .fixtures import BEARER, DESTINATION, ENDPOINT, SEAT, build_line, call_record, live_carrier, record_call

LOCKS = ('enabled', 'dial_enabled', 'row', 'approved', 'callback')


@tagged('post_install', '-at_install')
class TestActivationLocks(TransactionCase):
    def setUp(self):
        super().setUp()
        live_carrier(self)
        self.user = new_test_user(self.env, login='activation_agent',
                                  groups='base.group_user,connect.group_user')
        self.config, self.endpoint = build_line(self.env, self.user)
        self.row = self.user.connect_user.tool_assignment_ids
        self.settings = self.env['connect.settings'].with_user(self.user)
        self.intents = self.env['connect.apidaze.intent']
        self.key = 'k' * 43
        for active in (
                patch.object(type(self.intents), '_transaction', lambda model, fn: fn(model.env)),):
            active.start()
            self.addCleanup(active.stop)

    def locks(self, **off):
        """Open every lock but the ones named. Returns a context manager to enter."""
        state = {lock: not off.get(lock, False) for lock in LOCKS}
        self.row.role = 'active' if state['row'] else 'backup'
        self.endpoint.approved = True
        self.config.write({
            'enabled': state['enabled'], 'script_readback_hash': digest(BEARER) if state['callback'] else False,
            'callback_hash': digest(BEARER), 'dial_enabled': False})
        if state['dial_enabled']:
            self.config._turn_on_dialing()
        # Turned on first, which needs an approved phone, and approval taken away after it, as a person can.
        self.endpoint.approved = state['approved']
        return nullcontext()

    def originate(self):
        return self.settings._apidaze_place_call(DESTINATION, self.key)

    def fetch(self, carrier):
        return self.intents._callback(self.config.id, BEARER, carrier.fetches()[0])

    def dial(self, carrier):
        """The first fetch, which dials: the SIP phone answering is all it waits for. Returns the dial."""
        script = self.fetch(carrier)
        self.assertNotIn('<bind', script)
        return script

    def intent(self):
        return self.intents.search([('key', '=', self.key), ('user_id', '=', self.user.id)])

    def assertDials(self, script):
        self.assertIn('<dial ', script)

    # The matrix
    def test_ordinary_locks_place_without_calling_turned_on(self):
        combinations = list(product((True, False), repeat=len(LOCKS)))
        self.assertEqual(len(combinations), 32)
        dialed = []
        for values in combinations:
            state = dict(zip(LOCKS, values))
            self.env['connect.apidaze.intent'].sudo().search([
                ('user_id', '=', self.user.id)]).write({'state': 'completed'})
            self.key = ''.join('t' if value else 'f' for value in values).ljust(43, 'k')
            places = state['enabled'] and state['row'] and state['approved'] and state['callback']
            with self.subTest(**state), self.locks(**{k: not v for k, v in state.items()}), \
                    FakeCarrier() as carrier:
                if places:
                    self.assertEqual(self.originate()['state'], 'unknown')
                    self.assertDials(self.dial(carrier))
                    dialed.append(self.key)
                else:
                    with self.assertRaises(UserError):  # AccessError is one too.
                        self.originate()
                    self.assertFalse(carrier.requests)
                    self.assertFalse(self.intent())
        self.assertEqual(len(dialed), 2)

    def test_half_a_callback_does_not_open_its_lock(self):
        for values in ({'script_readback_hash': False}, {'callback_hash': False}):
            with self.subTest(**values), self.locks(), FakeCarrier() as carrier:
                self.config.write(values)
                with self.assertRaisesRegex(UserError, 'no callback address ready'):
                    self.originate()
                self.assertFalse(carrier.requests)

    def test_each_lock_closed_after_the_claim_stops_the_dial(self):
        for lock in LOCKS:
            self.key = lock.ljust(43, 'k')
            self.intents.sudo().search([('user_id', '=', self.user.id)]).write({'state': 'completed'})
            with self.subTest(lock=lock), self.locks(), FakeCarrier() as carrier:
                self.originate()
                params = carrier.fetches()[0]
                with self.locks(**{lock: True}):
                    script = self.intents._callback(self.config.id, BEARER, params)
                if lock == 'dial_enabled':
                    # Calling turned on is for placing a call, not for one already answered.
                    self.assertDials(script)
                    self.assertEqual((self.intent().state, self.intent().consumed), ('dialing', True))
                else:
                    self.assertEqual(script, xml())
                    self.assertNotEqual(self.intent().state, 'dialing')
                    self.assertFalse(self.intent().consumed)

    # Upgrade
    def test_an_upgraded_enabled_row_still_places(self):
        # The column an upgrade adds, read from the state the upgrade can leave it in.
        self.env.flush_all()
        self.env.cr.execute('UPDATE connect_apidaze_config SET dial_enabled = NULL WHERE id = %s', [self.config.id])
        self.env.invalidate_all()
        self.assertTrue(self.config.enabled and self.config.callback_ready)
        self.assertFalse(self.config.dial_enabled)
        with FakeCarrier() as carrier:
            self.assertEqual(self.originate()['state'], 'unknown')
            self.assertEqual(len(carrier.sent('POST')), 1)
        self.assertEqual(self.intent().state, 'unknown')
        self.assertFalse(self.config.dial_enabled)

    def test_no_stored_binding_opens_anything(self):
        self.config.sudo().write({'profile_binding': 'f' * 64})
        with FakeCarrier() as carrier:
            self.assertEqual(self.originate()['state'], 'unknown')
            self.assertEqual(len(carrier.sent('POST')), 1)
        self.assertFalse(self.config.dial_enabled)

    # Who can turn it on
    def test_a_write_cannot_turn_it_on(self):
        for name, config in (
                ('plain', self.config),
                ('superuser', self.config.sudo()),
                ('a context a request could send', self.config.with_context(connect_apidaze_deck_finish=True)),
                ('its text', self.config.with_context(connect_apidaze_deck_finish='_DECK_FINISH'))):
            with self.subTest(name), self.assertRaisesRegex(ValidationError, 'last step of Set up calling'):
                config.write({'dial_enabled': True})
        self.assertFalse(self.config.dial_enabled)

    def test_create_and_copy_cannot_turn_it_on(self):
        tool = self.env['connect.tool'].create({'name': 'Another', 'adapter': 'apidaze',
                                                'company_id': self.env.company.id})
        values = {'name': 'Another', 'tool_id': tool.id, 'company_id': self.env.company.id}
        configs = self.env['connect.apidaze.config']
        with self.assertRaisesRegex(ValidationError, 'last step of Set up calling'):
            configs.create(dict(values, dial_enabled=True))
        self.assertFalse(configs.with_context(default_dial_enabled=True).create(values).dial_enabled)
        self.config._turn_on_dialing()
        self.assertFalse(self.config.copy({
            'tool_id': self.env['connect.tool'].create({
                'name': 'A third', 'adapter': 'apidaze', 'company_id': self.env.company.id}).id,
            'application_hash': False}).dial_enabled)

    def test_the_finish_step_turns_it_on_and_it_turns_off_freely(self):
        self.assertFalse(self.config.dial_enabled)
        self.config._turn_on_dialing()
        self.assertTrue(self.config.dial_enabled)
        self.config.write({'dial_enabled': False})
        self.assertFalse(self.config.dial_enabled)

    def test_the_screen_shows_it_read_only(self):
        arch = self.env['connect.apidaze.config'].get_view(
            self.env.ref('connect_apidaze.view_connect_apidaze_config_form').id)['arch']
        self.assertRegex(arch, r'<field name="dial_enabled"[^>]*readonly="(1|True)"')
        self.assertNotIn('profile_binding', arch)
        self.assertTrue(self.env['connect.apidaze.config']._fields['dial_enabled'].readonly)
        self.assertNotIn('profile_binding', self.env['connect.apidaze.intent'].get_view(
            self.env.ref('connect_apidaze.view_connect_apidaze_intent_form').id)['arch'])

    # Off stops new calls, and nothing else
    def dialing(self):
        carrier = FakeCarrier().start()
        self.addCleanup(carrier.stop)
        self.originate()
        self.assertDials(self.dial(carrier))
        return carrier

    def test_turning_it_off_stops_new_calls_while_cleanup_still_acts(self):
        self.config._turn_on_dialing()
        carrier = self.dialing()
        self.config.write({'dial_enabled': False})
        sid = carrier.last_sid
        # Cleanup, fence and reconcile have no reason to ask.
        with patch.object(type(self.config), '_dialing_on', side_effect=AssertionError('asked')):
            self.intents.with_user(self.user)._reconcile(self.key, self.env.company.id)
            self.assertEqual(self.intent().state, 'dialing')
            self.assertEqual(self.settings._apidaze_end_call(self.key)['state'], 'completed')
        self.assertEqual([r.path for r in carrier.sent('DELETE')], ['calls/' + sid])
        self.assertEqual(self.intent().cleanup_receipts, {sid: 'absent'})
        self.key = 'n' * 43
        self.assertEqual(self.originate()['state'], 'unknown')
        self.assertEqual(len(carrier.sent('POST')), 2)
        self.assertFalse(self.config.dial_enabled)

    def test_a_late_fetch_after_it_is_off_is_still_fenced_and_named(self):
        self.config._turn_on_dialing()
        with FakeCarrier() as carrier:
            self.originate()
            params = carrier.fetches()[0]
            self.config.write({'dial_enabled': False})
            self.settings._apidaze_end_call(self.key)
            with patch.object(type(self.config), '_dialing_on', side_effect=AssertionError('asked')):
                self.assertEqual(self.intents._callback(self.config.id, BEARER, params), xml())
            self.assertEqual(self.intent().sid, carrier.last_sid)
            self.assertEqual(self.settings._apidaze_end_call(self.key)['state'], 'completed')
            self.assertEqual([r.path for r in carrier.sent('DELETE')], ['calls/' + carrier.last_sid])

    def test_a_refused_call_reads_no_credential(self):
        with self.locks(approved=True), \
                patch.object(type(self.config), '_credentials', side_effect=AssertionError('read')):
            with self.assertRaises(UserError):
                self.originate()

    # What turns calling on
    def test_turning_it_on_refuses_for_each_missing_gate_in_its_own_words(self):
        # The account check fails and the plan has no SIP phone.
        self.endpoint.write({'active': False})
        with patch.object(type(self.config), '_check_account', lambda config: ('credentials', words.ACCOUNT_WORDS['credentials'])):
            problems = self.config._turn_on_problems()
            self.assertEqual(problems, [words.TURN_ON_WORDS['account'] % {'words': words.ACCOUNT_WORDS['credentials']},
                                        words.TURN_ON_WORDS['phone']])
            with self.assertRaisesRegex(ValidationError, re.escape(words.ACCOUNT_WORDS['credentials'])):
                self.config._turn_on_dialing()
        self.assertEqual(self.config._turn_on_problems(), [words.TURN_ON_WORDS['phone']])
        with self.assertRaisesRegex(ValidationError, re.escape(words.TURN_ON_WORDS['phone'])):
            self.config._turn_on_dialing()
        self.endpoint.write({'active': True})
        self.assertEqual(self.config._turn_on_problems(), [])
        self.config._turn_on_dialing()
        self.assertTrue(self.config.dial_enabled)

    def test_an_account_at_an_older_address_can_still_be_turned_on_and_one_without_numbers_cannot(self):
        for state, passes in (('ok', True), ('address', True), ('attention', False), ('connection', False),
                              ('refused', False), ('unreachable', False), ('unclear', False), ('skipped', False)):
            with self.subTest(state), patch.object(
                    type(self.config), '_check_account', lambda config, state=state: (state, words.ACCOUNT_WORDS[state])):
                self.assertEqual(self.config._turn_on_problems() == [], passes)

    def test_a_sip_phone_on_another_plan_does_not_count(self):
        other = new_test_user(self.env, login='activation_other', groups='base.group_user,connect.group_user')
        other_config, _other_seat = build_line(self.env, other, bearer='o' * 43, api_key='synthetic-other',
                                               identity='other5073@sip.connect.invalid')
        self.endpoint.write({'active': False})
        self.assertEqual(self.config._turn_on_problems(), [words.TURN_ON_WORDS['phone']])
        self.assertEqual(other_config._turn_on_problems(), [])

    def test_a_sip_phone_nobody_approved_does_not_count_unless_setup_is_about_to_approve_it(self):
        self.endpoint.write({'approved': False})
        self.assertEqual(self.config._turn_on_problems(), [words.TURN_ON_WORDS['phone']])
        self.assertEqual(self.config._turn_on_problems(self.endpoint), [])

    def test_turned_on_stays_on_whatever_the_account_says_later(self):
        self.config._turn_on_dialing()
        for state in ('credentials', 'connection', 'refused', 'unreachable', 'unclear', 'skipped'):
            with self.subTest(state), patch.object(
                    type(self.config), '_check_account', lambda config, state=state: (state, words.ACCOUNT_WORDS[state])):
                self.assertTrue(self.config._dialing_on())
                self.assertTrue(self.config.dial_enabled)

    def test_one_sip_address_rings_first_for_one_person_on_a_plan(self):
        other = new_test_user(self.env, login='activation_second', groups='base.group_user,connect.group_user')
        spare = self.env['connect.apidaze.endpoint'].create({
            'config_id': self.config.id, 'user_id': other.id, 'endpoint_type': 'sipaccount',
            'identity': SEAT, 'caller_id': ENDPOINT})
        with self.assertRaisesRegex(ValidationError, words.SEAT_TAKEN):
            spare.write({'approved': True})

    def test_two_spellings_of_one_user_part_are_one_seat_however_they_were_written(self):
        other = new_test_user(self.env, login='activation_fourth', groups='base.group_user,connect.group_user')
        user, _at, domain = SEAT.partition('@')
        spare = self.env['connect.apidaze.endpoint'].create({
            'config_id': self.config.id, 'user_id': other.id, 'endpoint_type': 'sipaccount',
            'identity': user.capitalize() + '@' + domain, 'caller_id': ENDPOINT})
        with self.assertRaisesRegex(ValidationError, words.SEAT_TAKEN):
            spare.write({'approved': True})

    def test_an_underscore_in_an_address_is_not_a_wildcard_when_two_seats_are_compared(self):
        other = new_test_user(self.env, login='activation_third', groups='base.group_user,connect.group_user')
        near = self.env['connect.apidaze.endpoint'].create({
            'config_id': self.config.id, 'user_id': other.id, 'endpoint_type': 'sipaccount',
            'identity': 'seat_073@sip.connect.invalid', 'caller_id': ENDPOINT})
        near.write({'approved': True})
        self.assertTrue(near.approved and self.endpoint.approved)

    def test_turning_the_approval_off_is_always_allowed(self):
        self.endpoint.write({'approved': False})
        self.assertFalse(self.endpoint.approved)

    def test_a_new_address_on_a_phone_with_no_call_clears_its_approval(self):
        self.assertTrue(self.endpoint.approved)
        self.endpoint.write({'identity': 'seat5074@sip.connect.invalid'})
        self.assertEqual((self.endpoint.approved, self.endpoint.identity), (False, 'seat5074@sip.connect.invalid'))

    def test_a_new_caller_id_clears_the_approval_too_and_the_same_one_does_not(self):
        self.endpoint.write({'caller_id': self.endpoint.caller_id})
        self.assertTrue(self.endpoint.approved)
        self.endpoint.write({'caller_id': '+12025550103'})
        self.assertFalse(self.endpoint.approved)

    def test_a_new_address_cannot_be_written_with_the_approval_it_would_clear(self):
        self.endpoint.write({'identity': 'seat5074@sip.connect.invalid', 'approved': True})
        self.assertEqual((self.endpoint.identity, self.endpoint.approved), ('seat5074@sip.connect.invalid', False))

    def test_a_phone_with_a_call_on_it_cannot_change_address_or_caller_id(self):
        record_call(self.env, self.endpoint)
        for values in ({'identity': 'seat5074@sip.connect.invalid'}, {'caller_id': '+12025550103'}):
            with self.subTest(values), self.assertRaisesRegex(ValidationError, 'cannot be reassigned'):
                self.endpoint.write(values)
        self.assertTrue(self.endpoint.approved)

    def test_an_archived_phone_is_left_out_of_every_search_and_still_binds_its_calls(self):
        call = record_call(self.env, self.endpoint)
        self.endpoint.write({'active': False, 'approved': False})
        self.assertFalse(self.env['connect.apidaze.endpoint'].search([('id', '=', self.endpoint.id)]))
        self.config._authorize_custody(self.endpoint, self.user, cleanup=True)
        self.assertEqual(call.endpoint_id, self.endpoint)

    # The answer window
    def test_the_answer_window_has_to_fit_the_ring_limit(self):
        self.assertEqual(self.config.ring_limit, DEFAULT_RING)
        self.assertEqual(self.config.answer_window, 60)
        self.config.write({'answer_window': DEFAULT_RING})
        for values in ({'answer_window': DEFAULT_RING - 1}, {'ring_limit': DEFAULT_RING + 1},
                       {'ring_limit': 40, 'answer_window': 39}, {'answer_window': 0}):
            with self.subTest(values), self.assertRaisesRegex(ValidationError, 'at least the ring limit'):
                self.config.write(values)
        self.config.write({'ring_limit': 40, 'answer_window': 40})
        self.assertEqual((self.config.ring_limit, self.config.answer_window), (40, 40))

    def test_a_new_plan_starts_with_a_window_that_fits(self):
        tool = self.env['connect.tool'].create({'name': 'Another', 'adapter': 'apidaze', 'company_id': self.env.company.id})
        made = self.env['connect.apidaze.config'].create(
            {'name': 'Another', 'tool_id': tool.id, 'company_id': self.env.company.id})
        self.assertEqual(made.answer_window, 60)

    # Neutralize
    def neutralize(self):
        with file_open('connect_apidaze/data/neutralize.sql') as sql:
            self.env.flush_all()
            self.env.cr.execute(sql.read())
        self.env.invalidate_all()

    def test_neutralize_turns_it_off(self):
        self.config._turn_on_dialing()
        self.neutralize()
        self.assertFalse(self.config.dial_enabled)
        self.assertFalse(self.config.enabled)

    # What source says
    def test_the_wire_map_is_what_the_code_reads(self):
        sid = '11111111-1111-4111-8111-111111111111'
        self.assertEqual((wire.CALL_UUID, wire.NONCE, wire.ENDPOINT, wire.STATUS, wire.ANSWERED),
                         ('call_uuid', 'dest', 'cid_num', 'callstate', 'ACTIVE'))
        self.assertEqual(set(call_record(sid, 'n' * 43, ENDPOINT[1:])),
                         {wire.CALL_UUID, wire.NONCE, wire.ENDPOINT, wire.STATUS})
        self.assertEqual(child_ids([], sid), [])
        with self.assertRaisesRegex(ProviderError, 'unverified_children'):
            child_ids([{'uuid': sid, 'parent_uuid': sid}], sid)
