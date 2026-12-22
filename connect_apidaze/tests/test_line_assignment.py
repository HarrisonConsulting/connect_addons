"""Adding a person: no first-row takeover, and their SIP phone is approved only when they are added.

What they use today stays exactly where it is.
"""
import json
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged

from ..tools import words
from ..tools.parameters import parameter_key
from ..tools.policy import digest
from .deck_helpers import whole_numbers
from .fake_carrier import FakeCarrier
from .fixtures import live_database, record_call, shell_endpoints

SIP = 'agent5073@sip.connect.invalid'
OTHER_SIP = 'agent5074@sip.connect.invalid'
LISTED = '+12025550199'


class LineCase(TransactionCase):
    def setUp(self):
        super().setUp()
        live_database(self)
        self.admin = new_test_user(self.env, login='apidaze_line_admin',
                                   groups='base.group_user,base.group_system,connect.group_user')
        self.person = new_test_user(self.env, login='apidaze_line_person', name='Line Person',
                                    groups='base.group_user,connect.group_user')
        Tool = self.env['connect.tool']
        # Without connect_twilio there is no such line: a test that needs one says so with needs_twilio().
        self.twilio = Tool.browse()
        if 'twilio' in Tool._fields['adapter'].get_values(self.env):
            self.twilio = Tool.search([('adapter', '=', 'twilio')], limit=1) or Tool.create(
                {'name': 'Twilio line', 'adapter': 'twilio', 'company_id': False})
        self.tool = Tool.create({'name': 'Plan line', 'adapter': 'apidaze', 'company_id': self.env.company.id})
        self.config = self.env['connect.apidaze.config'].create(
            {'name': 'Plan line', 'tool_id': self.tool.id, 'company_id': self.env.company.id})
        parameters = self.env['ir.config_parameter'].sudo()
        parameters.set_param(parameter_key(self.config.customer_identity, 'api_key'), 'synthetic-line-key')
        parameters.set_param(parameter_key(self.config.customer_identity, 'secret'), 'synthetic-line-secret')
        self.fake = FakeCarrier().start()
        self.addCleanup(self.fake.stop)
        self.config.action_sync_numbers()
        self.number = self.config._number_rows()
        self.Deck = self.env['connect.apidaze.person.onboarding'].with_user(self.admin)

    def connect_user(self, **values):
        return self.env['connect.user'].create(dict({'user': self.person.id}, **values))

    def rows(self, connect_user=None):
        connect_user = connect_user or self.person.connect_user
        return [(row.tool_id, row.use, row.role) for row in connect_user.tool_assignment_ids.sorted('sequence')]

    def assign(self, connect_user):
        with self.env.cr.savepoint():
            return self.Deck._assign_line(connect_user, self.tool)

    def needs_twilio(self):
        if 'twilio' not in self.env['connect.user']._fields['originate_provider'].get_values(self.env):
            self.skipTest('Needs connect_twilio')


@tagged('post_install', '-at_install')
class TestLineAssignment(LineCase):
    def test_rowless_with_stored_voice_and_message_keeps_both(self):
        self.needs_twilio()
        person = self.connect_user()
        person.with_context(connect_skip_provider_mirror=True).write(
            {'originate_provider': 'twilio', 'message_provider': 'twilio'})
        self.assign(person)
        self.assertEqual(self.rows(person), [(self.twilio, 'both', 'active'), (self.tool, 'voice', 'active')])
        self.assertEqual((person.originate_provider, person.message_provider), ('twilio', 'twilio'))
        self.assertEqual(person.first_tool('voice'), self.twilio)

    def test_rowless_with_stored_voice_only(self):
        self.needs_twilio()
        person = self.connect_user()
        person.write({'originate_provider': 'twilio'})
        self.assign(person)
        self.assertEqual(self.rows(person), [(self.twilio, 'voice', 'active'), (self.tool, 'voice', 'active')])
        self.assertEqual((person.originate_provider, person.message_provider), ('twilio', False))

    def test_rowless_with_stored_message_only_gets_voice_and_keeps_message(self):
        self.needs_twilio()
        person = self.connect_user()
        person.write({'message_provider': 'twilio'})
        self.assign(person)
        self.assertEqual(self.rows(person), [(self.twilio, 'message', 'active'), (self.tool, 'voice', 'active')])
        self.assertEqual((person.originate_provider, person.message_provider), ('apidaze', 'twilio'))

    def test_rowless_with_different_voice_and_message_gets_two_rows(self):
        self.needs_twilio()
        if 'voicetel' not in self.env['connect.user']._fields['originate_provider'].get_values(self.env):
            self.skipTest('Needs connect_voicetel')
        voicetel = self.env['connect.tool'].create({'name': 'Second service', 'adapter': 'voicetel', 'company_id': False})
        self.env['connect.tool'].search([('adapter', '=', 'voicetel'), ('id', '!=', voicetel.id)]).write({'active': False})
        person = self.connect_user()
        person.write({'originate_provider': 'voicetel', 'message_provider': 'twilio'})
        self.assign(person)
        self.assertEqual(self.rows(person), [(voicetel, 'voice', 'active'), (self.twilio, 'message', 'active'),
                                             (self.tool, 'voice', 'active')])
        self.assertEqual((person.originate_provider, person.message_provider), ('voicetel', 'twilio'))

    def test_row_owner_gets_the_new_row_last_and_stays_first_on_the_old_one(self):
        self.needs_twilio()
        person = self.connect_user()
        self.env['connect.user.tool'].create(
            {'user_id': person.id, 'tool_id': self.twilio.id, 'use': 'both', 'sequence': 40})
        row = self.assign(person)
        self.assertEqual(row.sequence, 50)
        self.assertEqual(row.use, 'voice')
        self.assertEqual(row.role, 'active')
        self.assertEqual(person.first_tool('voice'), self.twilio)
        self.assertEqual((person.originate_provider, person.message_provider), ('twilio', 'twilio'))

    def test_no_provider_at_all_has_this_as_the_one_line(self):
        person = self.connect_user()
        self.assign(person)
        self.assertEqual(self.rows(person), [(self.tool, 'voice', 'active')])
        self.assertEqual((person.originate_provider, person.message_provider), ('apidaze', False))

    def test_the_empty_selection_is_filled_only_by_the_row_rule(self):
        person = self.connect_user()
        ConnectUser = type(self.env['connect.user'])
        with patch.object(ConnectUser, '_sync_provider_mirror', lambda users: None):
            self.assign(person)
        self.assertEqual(self.rows(person), [(self.tool, 'voice', 'active')])
        self.assertFalse(person.originate_provider, 'Only the mirror writes the selection, never this deck.')
        self.assertFalse(person.message_provider)
        person._sync_provider_mirror()
        self.assertEqual((person.originate_provider, person.message_provider), ('apidaze', False))

    def test_a_first_voice_row_elsewhere_leaves_the_empty_selection_empty(self):
        desk = self.env['connect.tool'].create({'name': 'Desk', 'adapter': 'sip'})
        person = self.connect_user()
        self.env['connect.user.tool'].create({'user_id': person.id, 'tool_id': desk.id, 'use': 'voice'})
        self.assertFalse(person.originate_provider)
        self.assign(person)
        self.assertEqual(self.rows(person), [(desk, 'voice', 'active'), (self.tool, 'voice', 'active')])
        self.assertFalse(person.originate_provider)
        self.assertEqual(person.first_tool('voice'), desk)

    def test_a_message_only_row_keeps_message_and_the_voice_row_is_first_for_voice(self):
        self.needs_twilio()
        person = self.connect_user()
        self.env['connect.user.tool'].create({'user_id': person.id, 'tool_id': self.twilio.id, 'use': 'message'})
        self.assign(person)
        self.assertEqual((person.originate_provider, person.message_provider), ('apidaze', 'twilio'))

    def test_stored_on_this_provider_with_no_row(self):
        person = self.connect_user()
        person.write({'originate_provider': 'apidaze'})
        self.assign(person)
        self.assertEqual(self.rows(person), [(self.tool, 'voice', 'active')])
        self.assertEqual(person.originate_provider, 'apidaze')

    def test_running_it_twice_changes_nothing(self):
        person = self.connect_user()
        first = self.assign(person)
        self.assertEqual(self.assign(person), first)
        self.assertEqual(len(person.tool_assignment_ids), 1)

    # Refusing
    def test_a_backup_row_keeps_its_place(self):
        self.needs_twilio()
        person = self.connect_user()
        self.env['connect.user.tool'].create(
            {'user_id': person.id, 'tool_id': self.twilio.id, 'use': 'voice', 'role': 'backup'})
        before = self.rows(person)
        with self.assertRaisesRegex(UserError, 'nothing was changed'):
            self.assign(person)
        self.assertEqual(self.rows(person), before)

    def test_a_stored_selection_the_rows_disagree_with_refuses(self):
        self.needs_twilio()
        person = self.connect_user()
        self.env['connect.user.tool'].create({'user_id': person.id, 'tool_id': self.twilio.id, 'use': 'voice'})
        person.with_context(connect_skip_provider_mirror=True).write({'message_provider': 'twilio'})
        with self.assertRaisesRegex(UserError, 'nothing was changed'):
            self.assign(person)
        self.assertEqual(person.message_provider, 'twilio')
        self.assertEqual(len(person.tool_assignment_ids), 1)

    def test_a_stored_voice_selection_the_rows_do_not_back_refuses(self):
        self.needs_twilio()
        person = self.connect_user()
        self.env['connect.user.tool'].create({'user_id': person.id, 'tool_id': self.twilio.id, 'use': 'message'})
        person.with_context(connect_skip_provider_mirror=True).write({'originate_provider': 'twilio'})
        with self.assertRaisesRegex(UserError, 'nothing was changed'):
            self.assign(person)
        self.assertEqual(person.originate_provider, 'twilio')
        self.assertEqual(len(person.tool_assignment_ids), 1)

    def test_a_stored_selection_with_no_service_refuses(self):
        self.needs_twilio()
        person = self.connect_user()
        person.write({'originate_provider': 'twilio'})
        self.env['connect.tool'].search([('adapter', '=', 'twilio')]).write({'active': False})
        with self.assertRaisesRegex(UserError, 'no single service'):
            self.assign(person)
        self.assertFalse(person.tool_assignment_ids)
        self.assertEqual(person.originate_provider, 'twilio')

    def test_two_services_it_would_have_to_guess_between_refuses(self):
        self.needs_twilio()
        self.env['connect.tool'].create({'name': 'Twilio again', 'adapter': 'twilio', 'company_id': False})
        person = self.connect_user()
        person.write({'originate_provider': 'twilio'})
        with self.assertRaisesRegex(UserError, 'no single service'):
            self.assign(person)

    def test_this_plan_as_a_backup_or_for_texts_refuses(self):
        person = self.connect_user()
        row = self.env['connect.user.tool'].create(
            {'user_id': person.id, 'tool_id': self.tool.id, 'use': 'voice', 'role': 'backup'})
        with self.assertRaisesRegex(UserError, 'backup or for texts'):
            self.assign(person)
        row.write({'use': 'message', 'role': 'active'})
        with self.assertRaisesRegex(UserError, 'backup or for texts'):
            self.assign(person)

    # Twilio still mounts
    def lines(self, person):
        def token(model, nonce=False):
            return ({'token': 'synthetic', 'edge': 'x'} if model._get_phone_provider() == 'twilio'
                    else {'token': False})
        ConnectUser = type(self.env['connect.user'])
        with patch.object(ConnectUser, 'get_client_token', token):
            return self.env['connect.user'].with_user(person).get_phone_lines()

    def test_a_person_given_a_plan_still_mounts_twilio(self):
        self.needs_twilio()
        person = self.connect_user()
        self.env['connect.user.tool'].create({'user_id': person.id, 'tool_id': self.twilio.id, 'use': 'both'})
        before = self.lines(self.person)
        self.assign(person)
        after = self.lines(self.person)
        self.assertEqual([line['provider'] for line in before['lines']], ['twilio'])
        twilio = [line for line in after['lines'] if line['provider'] == 'twilio']
        self.assertEqual(len(twilio), 1)
        self.assertEqual(twilio[0]['token_data']['token'], 'synthetic')
        self.assertEqual(self.env['connect.user'].with_user(self.person)._get_phone_provider(), 'twilio')

    def test_a_person_with_only_a_stored_selection_still_mounts_twilio(self):
        self.needs_twilio()
        person = self.connect_user()
        person.write({'originate_provider': 'twilio', 'message_provider': 'twilio'})
        self.assign(person)
        lines = self.lines(self.person)['lines']
        self.assertEqual([line['token_data']['token'] for line in lines if line['provider'] == 'twilio'],
                         ['synthetic'])
        self.assertEqual(self.env['connect.user'].with_user(self.person)._get_phone_provider(), 'twilio')


@tagged('post_install', '-at_install')
class TestPersonDeck(LineCase):
    def deck(self, **values):
        return self.Deck.create(dict({'config_id': self.config.id, 'user_id': self.person.id}, **values))

    def at(self, step, deck=None):
        deck = deck or self.deck()
        if deck.step == '1' and int(step) > 1:
            deck.action_continue()
        if deck.step == '2' and int(step) > 2:
            deck.write({'caller_number_id': self.number.id})
            deck.action_continue()
        if deck.step == '3' and int(step) > 3:
            deck.write({'sip_address': SIP})
            deck.action_continue()
        self.assertEqual(deck.step, str(step))
        return deck

    def endpoints(self):
        return self.env['connect.apidaze.endpoint'].with_context(active_test=False).search(
            [('user_id', '=', self.person.id)], order='id')

    def test_only_a_system_administrator(self):
        with self.assertRaisesRegex(AccessError, 'Only a system administrator'):
            self.env['connect.apidaze.person.onboarding'].with_user(self.person).sudo().create(
                {'config_id': self.config.id})

    def test_progress_is_held_by_the_server(self):
        for values in ({'step': '4'}, {'finished': True}, {'endpoint_id': 1}):
            with self.subTest(values=values), self.assertRaises(AccessError):
                self.deck(**values)
            with self.subTest(values=values), self.assertRaises(AccessError):
                self.deck().write(values)

    def test_the_steps_are_who_caller_id_how_they_answer_confirm(self):
        self.assertEqual(self.Deck._fields['step'].selection,
                         [('1', '1 · Who'), ('2', '2 · Caller ID'), ('3', '3 · Their SIP phone'), ('4', '4 · Confirm')])
        self.assertNotIn('owns_device', self.Deck._fields)
        arch = self.env.ref('connect_apidaze.view_apidaze_person_onboarding_form').arch
        self.assertNotIn('owns_device', arch)
        positions = [arch.index('o_apidaze_person_step_%d' % number) for number in (1, 2, 3, 4)]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('name="sip_address"', arch)
        self.assertNotIn('seat_kind', arch)
        self.assertNotIn('seat_kind', self.Deck._fields)
        for gone in ('action_call_them', 'action_check_code', 'check_code', 'device_number'):
            self.assertNotIn(gone, arch)

    def test_continue_writes_an_unapproved_sip_phone_and_nothing_else_yet(self):
        deck = self.at(3)
        deck.write({'sip_address': ' SIP:agent5073@SIP.Connect.Invalid '})
        deck.action_continue()
        endpoint = self.endpoints()
        self.assertEqual((endpoint.identity, endpoint.caller_id, endpoint.endpoint_type, endpoint.user_id,
                          endpoint.approved), (SIP, LISTED, 'sipaccount', self.person, False))
        self.assertEqual((deck.step, deck.endpoint_id), ('4', endpoint))
        self.assertEqual(deck.step_notes['3']['note'], words.PERSON_PHONE_SET % {'phone': SIP})
        self.assertFalse(self.person.connect_user)
        self.assertFalse(self.number.user_ids)

    def test_finishing_writes_the_rest_all_at_once_and_clears_what_was_typed(self):
        deck = self.at(4)
        self.assertFalse(self.endpoints().approved)
        self.assertFalse(self.person.connect_user)
        self.assertFalse(self.number.user_ids)
        deck.action_finish()
        endpoint = self.endpoints()
        self.assertEqual((endpoint.identity, endpoint.caller_id, endpoint.endpoint_type, endpoint.approved),
                         (SIP, LISTED, 'sipaccount', True))
        self.assertIn(self.person, self.number.user_ids)
        self.person.invalidate_recordset(['connect_user'])
        self.assertEqual(self.rows(), [(self.tool, 'voice', 'active')])
        self.assertTrue(deck.finished)
        self.assertEqual(self.person.connect_user._apidaze_caller_ids(self.config), [LISTED])
        self.assertEqual(self.person.connect_user._apidaze_seat(self.config), endpoint)
        self.assertTrue(self.config._line_held_by(self.person))
        self.assertIn(words.PERSON_ADDED % {'name': 'Line Person', 'phone': SIP, 'caller': '•••• 0199'}, deck.summary)
        self.assertFalse(deck.sip_address)

    def test_nothing_here_holds_a_whole_number(self):
        deck = self.at(4)
        deck.action_finish()
        text = json.dumps(deck.step_notes) + deck.summary + (deck.notice or '')
        self.env.flush_all()
        self.env.cr.execute('SELECT row_to_json(t)::text FROM connect_apidaze_person_onboarding t WHERE id = %s',
                            [deck.id])
        row = self.env.cr.fetchone()[0]
        self.assertFalse(whole_numbers(text), text)
        for value in (LISTED, LISTED[1:], digest(SIP), digest(LISTED)):
            self.assertNotIn(value, text + row)

    def test_finish_is_only_at_the_last_step_and_no_phone_is_approved_before_it(self):
        deck = self.at(3)
        with self.assertRaisesRegex(UserError, 'Enter the SIP address'):
            deck.action_continue()
        deck.write({'sip_address': SIP})
        deck.action_continue()
        self.assertFalse(self.endpoints().approved)
        deck.action_back()
        with self.assertRaisesRegex(UserError, 'not available'):
            deck.action_finish()
        self.assertFalse(self.endpoints().approved)

    def test_a_phone_lost_before_the_end_refuses_to_finish(self):
        deck = self.at(4)
        self.endpoints().sudo().write({'active': False})
        deck._store({'binding': deck._fingerprint()})
        with self.assertRaisesRegex(UserError, 'changed'):
            deck.action_finish()
        self.assertFalse(self.endpoints().approved or self.number.user_ids)

    def test_an_address_changed_after_continue_is_not_the_one_that_was_added(self):
        deck = self.at(4)
        deck.write({'sip_address': OTHER_SIP})
        with self.assertRaisesRegex(UserError, 'changed'):
            deck.action_finish()
        self.assertFalse(self.endpoints().approved)

    def test_a_changed_address_after_a_call_is_a_new_phone_and_the_old_one_still_closes(self):
        deck = self.at(4)
        old = self.endpoints()
        old_call = record_call(self.env, old)
        deck.action_back()
        deck.write({'sip_address': OTHER_SIP})
        deck.action_continue()
        new = self.endpoints() - old
        self.assertEqual((new.identity, new.active, new.approved), (OTHER_SIP, True, False))
        self.assertEqual((old.identity, old.active, old.approved), (SIP, False, False))
        self.assertEqual(deck.endpoint_id, new)
        # What the old one placed is still bound to it, so it can still be ended and closed.
        self.config._authorize_custody(old, self.person, cleanup=True)
        self.assertEqual(old_call.endpoint_id, old)
        self.assertEqual(self.env['connect.apidaze.endpoint'].search([('user_id', '=', self.person.id)]), new)

    def test_a_sip_phone_the_person_has_already_is_offered_and_kept(self):
        endpoint = self.env['connect.apidaze.endpoint'].create({
            'config_id': self.config.id, 'user_id': self.person.id, 'endpoint_type': 'sipaccount',
            'identity': SIP, 'caller_id': LISTED})
        deck = self.at(3)
        self.assertEqual(deck.sip_address, SIP)
        deck.action_continue()
        deck.action_finish()
        self.assertEqual(self.endpoints(), endpoint)
        self.assertTrue(endpoint.approved)

    def test_a_phone_with_no_call_on_it_changes_in_place(self):
        endpoint = self.env['connect.apidaze.endpoint'].create({
            'config_id': self.config.id, 'user_id': self.person.id, 'endpoint_type': 'sipaccount',
            'identity': 'old5107@sip.connect.invalid', 'caller_id': '+12025550108'})
        deck = self.at(3)
        self.assertEqual(deck.sip_address, 'old5107@sip.connect.invalid', 'The phone it has today is offered.')
        deck.write({'sip_address': SIP})
        deck.action_continue()
        self.assertEqual(self.endpoints(), endpoint)
        self.assertEqual((endpoint.identity, endpoint.caller_id, endpoint.approved), (SIP, LISTED, False))

    def sip_seat(self, approved):
        return self.env['connect.apidaze.endpoint'].create({
            'config_id': self.config.id, 'user_id': self.person.id, 'endpoint_type': 'sipaccount',
            'identity': SIP, 'caller_id': LISTED, 'approved': approved})

    def test_a_browser_seat_made_in_the_shell_is_switched_off_when_a_sip_phone_is_added(self):
        browser = shell_endpoints(self.env).create({
            'config_id': self.config.id, 'user_id': self.person.id, 'endpoint_type': 'browser',
            'identity': 'x', 'caller_id': LISTED, 'approved': True})
        deck = self.at(3)
        deck.write({'sip_address': SIP})
        deck.action_continue()
        deck.action_finish()
        self.assertFalse(browser.approved)
        self.assertTrue(self.endpoints().filtered(lambda row: row.endpoint_type == 'sipaccount').approved)

    def test_the_seat_an_approved_browser_seat_holds_rings_after_the_deck_and_gives_the_panel_its_key(self):
        sip = self.sip_seat(True)
        deck = self.at(3)
        deck.write({'sip_address': SIP})
        deck.action_continue()
        deck.action_finish()
        sip.write({'approved': False})
        browser = shell_endpoints(self.env).create({
            'config_id': self.config.id, 'user_id': self.person.id, 'endpoint_type': 'browser',
            'identity': 'x', 'caller_id': LISTED, 'approved': True})
        self.assertEqual(self.number._inbound_target(), (self.person, browser))
        (stage,) = self.number._inbound_stages([0])
        self.assertEqual(stage.browsers, (browser.id,))
        line = self.env['connect.user']._apidaze_browser_line(self.config, browser)
        self.assertEqual((line['media'], line['token']), ('browser', 'synthetic-line-key'))

    def test_a_person_with_two_sip_phones_on_the_plan_is_refused_in_words(self):
        for identity in (SIP, OTHER_SIP):
            self.env['connect.apidaze.endpoint'].create({
                'config_id': self.config.id, 'user_id': self.person.id, 'endpoint_type': 'sipaccount',
                'identity': identity, 'caller_id': LISTED})
        with self.assertRaisesRegex(UserError, 'more than one SIP phone'):
            self.deck().action_continue()

    def test_a_takeover_at_the_end_saves_nothing(self):
        self.needs_twilio()
        person = self.connect_user()
        self.env['connect.user.tool'].create(
            {'user_id': person.id, 'tool_id': self.twilio.id, 'use': 'voice', 'role': 'backup'})
        deck = self.at(4)
        with self.env.cr.savepoint(), self.assertRaisesRegex(UserError, 'nothing was changed'):
            with self.env.cr.savepoint():
                deck.action_finish()
        self.assertFalse(self.endpoints().approved)
        self.assertFalse(self.number.user_ids)
        self.assertEqual(len(person.tool_assignment_ids), 1)

    def test_who_can_be_added(self):
        cases = {
            'no Connect access': (new_test_user(self.env, login='apidaze_no_access', groups='base.group_user'),
                                  'does not have Connect access'),
            'portal': (new_test_user(self.env, login='apidaze_portal', groups='base.group_portal'), 'cannot use Connect'),
        }
        other_company = self.env['res.company'].create({'name': 'Elsewhere'})
        elsewhere = new_test_user(self.env, login='apidaze_elsewhere', groups='base.group_user,connect.group_user',
                                  company_id=other_company.id, company_ids=[(6, 0, other_company.ids)])
        cases['another company'] = (elsewhere, 'not in the company')
        for name, (user, said) in cases.items():
            with self.subTest(name), self.assertRaisesRegex(UserError, said):
                self.deck(user_id=user.id).action_continue()

    def test_a_person_must_be_chosen(self):
        with self.assertRaisesRegex(UserError, 'Choose a plan and a person'):
            self.Deck.create({'config_id': self.config.id, 'user_id': False}).action_continue()

    def test_the_sip_address_is_asked_for_and_refused_in_words(self):
        deck = self.at(3)
        with self.assertRaisesRegex(UserError, 'Enter the SIP address'):
            deck.action_continue()
        for bad in ('agent', '@host.invalid', 'agent@host.invalid;transport=tls', '+12025555073', 'a<b>@host.invalid'):
            deck.write({'sip_address': bad})
            with self.subTest(bad), self.assertRaisesRegex(UserError, 'like name@domain'):
                deck.action_continue()
        self.assertFalse(self.endpoints())
        self.assertEqual(deck.step, '3')

    def test_an_address_typed_the_way_people_paste_it(self):
        deck = self.at(3)
        deck.write({'sip_address': 'sip:agent5073@SIP.Connect.Invalid'})
        deck.action_continue()
        self.assertEqual(self.endpoints().identity, SIP)

    def test_a_caller_id_comes_from_this_plan_and_stays_listed(self):
        deck = self.at(2)
        with self.assertRaisesRegex(UserError, 'Choose the caller ID'):
            deck.action_continue()
        deck.write({'caller_number_id': self.number.id})
        self.env['connect.apidaze.number']._apply_listed(self.config, ['+12025550198'])
        deck._store({'binding': deck._fingerprint()})
        with self.assertRaisesRegex(UserError, 'not on this plan now'):
            deck.action_continue()

    def test_the_caller_id_is_written_down_by_its_last_four_digits(self):
        deck = self.at(2)
        deck.write({'caller_number_id': self.number.id})
        deck.action_continue()
        self.assertEqual(deck.step_notes['2']['note'], 'Calls show •••• 0199.')

    def test_reading_numbers_only_reads(self):
        deck = self.at(2)
        self.fake.requests.clear()
        answer = deck.action_read_numbers()
        self.assertEqual(answer['params']['next']['res_id'], deck.id)
        self.assertEqual({(request.method, request.path) for request in self.fake.requests}, {('GET', 'numbers')})
        self.assertEqual(deck.step, '2')

    def test_reading_numbers_does_not_hide_a_change_made_elsewhere(self):
        deck = self.at(2)
        self.env['connect.user.tool'].create(
            {'user_id': self.connect_user().id, 'tool_id': self.tool.id, 'use': 'voice'})
        deck.action_read_numbers()
        self.assertEqual(deck.step, '1')
        self.assertIn('went back to the start', deck.notice)

    def test_finish_is_only_at_the_last_step(self):
        deck = self.at(3)
        with self.assertRaisesRegex(UserError, 'not available'):
            deck.action_finish()
        self.assertFalse(self.endpoints().approved)

    def test_a_change_elsewhere_starts_over_and_says_so(self):
        deck = self.at(4)
        self.env['connect.user.tool'].create(
            {'user_id': self.connect_user().id, 'tool_id': self.tool.id, 'use': 'voice'})
        deck.action_finish()
        self.assertEqual(deck.step, '1')
        self.assertIn('went back to the start', deck.notice)
        self.assertFalse(deck.finished)

    def test_an_archived_connect_user_refuses(self):
        self.connect_user(active=False)
        deck = self.at(4)
        with self.assertRaisesRegex(UserError, 'archived'):
            deck.action_finish()

    def test_it_never_turns_calling_on(self):
        self.at(4).action_finish()
        self.assertFalse(self.config.dial_enabled)

    def test_finishing_tells_the_person_in_their_panel_and_inbox_and_no_one_else(self):
        sent = []

        def bus_send(user, kind, message, subchannel=None):
            sent.append((user, kind, message))
        deck = self.at(4)
        before = self.env['mail.message'].search_count([('partner_ids', 'in', self.person.partner_id.id)])
        with patch.object(type(self.env['res.users']), '_bus_send', bus_send):
            deck.action_finish()
        ready = [entry for entry in sent if entry[1] == 'connect_apidaze_ready']
        self.assertEqual(len(ready), 1)
        user, _kind, message = ready[0]
        self.assertEqual(user, self.person)
        self.assertEqual(message, {'line_key': self.config._line_key(), 'label': self.config.name})
        self.assertFalse(whole_numbers(json.dumps(message)))
        notes = self.env['mail.message'].search([('partner_ids', 'in', self.person.partner_id.id)])
        self.assertEqual(len(notes), before + 1)
        text = notes.sorted('id')[-1].body
        self.assertIn(words.YOU_ARE_ADDED % {'plan': self.config.name, 'number': '•••• 0199'}, text)
        self.assertFalse(whole_numbers(text))
        self.assertEqual(self.fake.unexpected, [])
