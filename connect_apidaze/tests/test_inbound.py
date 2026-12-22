"""Incoming calls, against the fake carrier."""
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4
from xml.etree.ElementTree import fromstring

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import new_test_user, tagged

from ..tools.client import SCRIPT_GET_BUDGET, Client
from ..tools.policy import HELD_GRACE, SCRIPT_GETS_PER_MINUTE, WATCHDOG_GRACE, inbound_number, xml
from .call_case import CallCase
from .fixtures import (
    BEARER, CALLER, ENDPOINT, INBOUND_CALLER, OTHER_CONFIG_NUMBER, SEAT, build_line, make_endpoint, script_fetch)

ON_LINE = '+' + OTHER_CONFIG_NUMBER
SECOND_ON_LINE = '+12025550198'
# The rows of calls Connect rang: neither still waiting for the carrier nor refused by it.
RANG = [('state', '!=', 'parked'), '|', ('state', '!=', 'closed'), ('ending', '!=', 'refused')]


class InboundCase(CallCase):
    def setUp(self):
        super().setUp()
        self.numbers = self.env['connect.apidaze.number']
        self.numbers._apply_listed(self.config, [ON_LINE, SECOND_ON_LINE])
        self.number = self.number_row(ON_LINE)
        self.number.write({'user_ids': [(6, 0, self.user.ids)], 'label': 'Sales'})
        self.number_row(SECOND_ON_LINE).write({'user_ids': [(6, 0, self.user.ids)]})
        self.rows = self.env['connect.apidaze.inbound']
        self.notes = []
        bus = type(self.env['bus.bus'])
        before = bus._sendone
        notes = self.notes

        def sendone(model, target, kind, message):
            if kind == 'simple_notification':
                notes.append((target, message))
            return before(model, target, kind, message)
        active = patch.object(bus, '_sendone', sendone)
        active.start()
        self.addCleanup(active.stop)

    def number_row(self, e164):
        return self.numbers.search([('config_id', '=', self.config.id), ('e164', '=', e164)])

    def incoming(self, carrier, called=OTHER_CONFIG_NUMBER, bearer=BEARER, config=None, **extra):
        """A call comes in. When its first fetch is held, the carrier fetches again once the hold has reached it."""
        sid = carrier.receive(called)
        carrier.wait_for_script(sid)
        params = script_fetch(sid, called, **extra)
        script = self.intents._callback((config or self.config).id, bearer, params)
        carrier.hold(sid)
        if self.held(script):
            script = self.intents._callback((config or self.config).id, bearer, params)
        return sid, script

    def held(self, script):
        """Whether SCRIPT is the hold: ringing, a wait, and no hangup, so the carrier fetches again."""
        return [child.tag for child in fromstring(script).find('work')] == ['ringback', 'wait']

    def row(self, sid):
        found = self.rows.search([('sid', '=', sid)])
        found.invalidate_recordset()
        return found

    def after_hold(self, params, bearer=BEARER):
        """A first fetch, which is held whenever it is admitted, then the carrier's next fetch: its script."""
        script = self.intents._callback(self.config.id, bearer, params)
        if self.held(script):
            script = self.intents._callback(self.config.id, bearer, params)
        return script

    def assert_nothing_happened(self, script, sid=None):
        """A hangup, and nobody rung or told. A row the carrier never confirmed is parked or refused."""
        self.assertEqual(script, xml())
        self.assertFalse(self.rows.search_count(RANG))
        self.assertFalse(self.notes)
        if sid:
            self.assertFalse(self.env['connect.channel'].search_count([('sid', '=', sid)]))


@tagged('post_install', '-at_install')
class TestInbound(InboundCase):
    # The first fetch is held, and the carrier's next fetch rings
    def first_fetch(self, carrier):
        """A call whose GET answers absent until its script has answered it, and its first fetch: (sid, query, script)."""
        sid = carrier.receive(OTHER_CONFIG_NUMBER)
        carrier.wait_for_script(sid)
        params = script_fetch(sid, OTHER_CONFIG_NUMBER)
        return sid, params, self.fetch(params)

    def assert_held(self, script, sid):
        """The hold: ringing and a wait, no hangup, nothing dialed or named, and nobody rung or told."""
        self.assertTrue(self.held(script))
        for private in ('<dial', '<conference', SEAT, OTHER_CONFIG_NUMBER, INBOUND_CALLER):
            self.assertNotIn(private, script)
        row = self.row(sid)
        self.assertEqual((row.state, row.room), ('parked', False))
        self.assertFalse(row.user_id or row.rung_user_ids or self.notes)

    def test_a_sip_first_step_parks_then_dials(self):
        carrier = self.carrier()
        sid, params, script = self.first_fetch(carrier)
        self.assert_held(script, sid)
        self.assertFalse(carrier.requests)
        # The carrier fetches again before the hold has reached it: the GET says so, and the call is held again.
        self.assert_held(self.fetch(params), sid)
        self.assertEqual([request.path for request in carrier.sent('GET')], ['calls/' + sid])
        carrier.hold(sid)
        script = self.fetch(params)
        dial = fromstring(script).find('work').find('dial')
        self.assertEqual([(child.tag, child.text) for child in dial], [('sipaccount', SEAT)])
        row = self.row(sid)
        self.assertEqual((row.state, row.user_id, row.endpoint_id, row.caller),
                         ('open', self.user, self.endpoint, '+' + INBOUND_CALLER))
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(len(carrier.sent('GET')), 2)
        # It dials once: a later fetch that says nothing of a dial nobody took asks nothing and hangs up.
        self.assertEqual(self.fetch(params), xml())
        self.assertEqual(len(carrier.sent('GET')), 2)

    def test_a_parked_step_whose_refetch_never_comes_is_refused(self):
        carrier = self.carrier()
        sid, params, script = self.first_fetch(carrier)
        self.assert_held(script, sid)
        self.rows._cron_look()
        self.assertEqual(self.row(sid).state, 'parked')
        # Just past the window, a fetch the last hold sent may still be on its way, so the look waits.
        self.row(sid).write({'deadline': self.ago(1)})
        self.rows._cron_look()
        self.assertEqual(self.row(sid).state, 'parked')
        self.row(sid).write({'deadline': self.ago(HELD_GRACE + 1)})
        self.rows._cron_look()
        row = self.row(sid)
        self.assertEqual((row.state, row.ending, row.ledger_done), ('closed', 'refused', True))
        self.assertFalse(carrier.requests)
        carrier.hold(sid)
        self.assertEqual(self.fetch(params), xml())
        self.assertFalse(carrier.requests or self.notes)
        self.assertFalse(self.env['connect.channel'].search_count([('sid', '=', sid)]))

    def test_a_held_call_past_its_window_is_refused_by_its_own_fetch(self):
        carrier = self.carrier()
        sid, params, _script = self.first_fetch(carrier)
        self.row(sid).write({'deadline': self.ago(HELD_GRACE + 1)})
        carrier.hold(sid)
        self.assertEqual(self.fetch(params), xml())
        self.assertEqual(self.row(sid).state, 'parked')
        self.assertFalse(carrier.requests or self.notes)

    def test_the_fetch_the_last_hold_sent_is_answered_after_the_window(self):
        """A hold given just inside the window sends its fetch just after it. That fetch proves the caller is
        there, so it is asked about and rings when the GET confirms the call, or gets the stored route when the
        script has still not reached the carrier."""
        carrier = self.carrier()
        sid, params, _script = self.first_fetch(carrier)
        self.row(sid).write({'deadline': self.ago(1)})
        carrier.hold(sid)
        dial = fromstring(self.fetch(params)).find('work').find('dial')
        self.assertEqual([(child.tag, child.text) for child in dial], [('sipaccount', SEAT)])
        self.assertEqual(self.row(sid).state, 'open')
        self.notes.clear()
        sid, params, _script = self.first_fetch(carrier)
        self.row(sid).write({'deadline': self.ago(1)})
        self.assert_stored(self.fetch(params), sid)

    def assert_stored(self, script, sid):
        """The number's stored route rang the assigned phone with no hangup, and the call is out of the history."""
        work = fromstring(script).find('work')
        self.assertEqual([child.tag for child in work], ['dial'])
        self.assertEqual([(child.tag, child.text) for child in work.find('dial')], [('sipaccount', SEAT)])
        row = self.row(sid)
        self.assertEqual((row.state, row.ending, row.ledger_done, bool(row.stored_at)), ('closed', 'stored', True, True))
        self.assertFalse(self.notes)
        self.assertFalse(self.env['connect.channel'].search_count([('sid', '=', sid)]))

    def test_a_held_call_whose_get_gives_no_answer_gets_the_stored_route(self):
        """The held call's own fetch shows the carrier still has the caller, so a GET that cannot answer refuses
        nobody: the number's stored route rings, and a dial nobody took then takes a message."""
        for mode in ('non_json', 'unreachable'):
            with self.subTest(mode=mode):
                carrier = self.carrier(mode)
                sid = str(uuid4())
                params = script_fetch(sid, OTHER_CONFIG_NUMBER)
                self.assert_stored(self.after_hold(params), sid)
                self.assertEqual(len(carrier.sent('GET')), 1)
                message = self.fetch(dict(params, bridge_status='NO_ANSWER'))
                self.assertEqual([child.tag for child in fromstring(message).find('work')],
                                 ['answer', 'speak', 'record', 'hangup'])
                self.assertEqual(len(carrier.sent('GET')), 1)
                self.assertTrue(self.row(sid).voicemail)
                carrier.stop()

    def test_a_look_cannot_refuse_a_held_call_the_stored_route_took(self):
        """The fetch that hands a held call to the stored route marks it in the same transaction, so a look that
        runs before the stored route answers finds nothing to refuse, and a dial nobody took still takes a message."""
        carrier = self.carrier('unreachable')
        sid = str(uuid4())
        params = script_fetch(sid, OTHER_CONFIG_NUMBER)
        numbers = type(self.numbers)
        answer = numbers._stored_script

        def look_first(model, *args):
            self.rows.search([('sid', '=', sid)]).write({'deadline': self.ago(HELD_GRACE + 1)})
            self.rows._cron_look()
            return answer(model, *args)
        with patch.object(numbers, '_stored_script', look_first):
            self.assert_stored(self.after_hold(params), sid)
        message = self.fetch(dict(params, bridge_status='NO_ANSWER'))
        self.assertEqual([child.tag for child in fromstring(message).find('work')],
                         ['answer', 'speak', 'record', 'hangup'])
        carrier.stop()

    def test_a_held_call_whose_script_never_reaches_the_carrier_gets_the_stored_route(self):
        """A GET that says the script has not reached the call holds it again while the window lasts, and at the
        end of the window the stored route rings instead of the caller being refused."""
        carrier = self.carrier()
        sid, params, _script = self.first_fetch(carrier)
        self.assert_held(self.fetch(params), sid)
        self.row(sid).write({'deadline': fields.Datetime.now() + timedelta(seconds=1)})
        self.assert_stored(self.fetch(params), sid)
        self.assertEqual(len(carrier.sent('GET')), 2)

    def test_a_fetch_that_says_the_held_call_is_ending_asks_nothing(self):
        carrier = self.carrier()
        sid, params, _script = self.first_fetch(carrier)
        carrier.hold(sid)
        self.assertEqual(self.fetch(dict(params, exiting='true')), xml())
        self.assertFalse(carrier.requests or self.notes)
        self.assertEqual(self.row(sid).state, 'parked')

    def test_the_one_phone_rings_and_nothing_else_is_asked(self):
        carrier = self.carrier()
        for _unused in range(2):
            sid, script = self.incoming(carrier)
            self.assertIn('<dial ', script)
            self.assertNotIn('<record', script)
            self.assertTrue(self.row(sid))
        self.assertEqual(len(carrier.sent('GET')), 2)
        # Each call counts its hold and the GET that rang it.
        self.env.cr.execute('SELECT script_get_count FROM connect_apidaze_config WHERE id=%s', [self.config.id])
        self.assertEqual(self.env.cr.fetchone()[0], 4)
        self.config.write({'dial_enabled': False})
        sid, script = self.incoming(carrier)
        self.assertIn('<dial ', script)
        self.assertNotIn('<record', script)
        self.assertTrue(self.row(sid))
        self.env.cr.execute('SELECT script_get_count FROM connect_apidaze_config WHERE id=%s', [self.config.id])
        self.assertEqual(self.env.cr.fetchone()[0], 6)

    # A real call
    def test_the_get_waits_no_longer_than_any_other_script_fetch(self):
        carrier = self.carrier()
        client = 'odoo.addons.connect_apidaze.models.inbound.Client'
        with patch(client, wraps=Client) as made:
            self.incoming(carrier)
        self.assertEqual(made.call_args.kwargs['budget'], SCRIPT_GET_BUDGET)

    def test_a_call_to_the_line_number_rings_the_sip_phone(self):
        carrier = self.carrier()
        sid, script = self.incoming(carrier)
        root = fromstring(script)
        work = root.find('work')
        self.assertEqual([child.tag for child in work], ['dial', 'hangup'])
        dial = work.find('dial')
        self.assertEqual(dial.attrib, {'timeout': str(self.config.ring_limit),
                                       'max-call-duration': str(self.config._talk_seconds()),
                                       'caller-id-number': OTHER_CONFIG_NUMBER})
        self.assertEqual([(child.tag, child.text) for child in dial], [('sipaccount', SEAT)])
        self.assertIsNone(dial.find('number'))
        row = self.row(sid)
        self.assertEqual((row.user_id, row.endpoint_id, row.number_id, row.caller, row.state),
                         (self.user, self.endpoint, self.number, '+' + INBOUND_CALLER, 'open'))
        self.assertEqual(row.tool_id, self.config.tool_id)
        self.assertEqual([(request.method, request.path) for request in carrier.requests], [('GET', 'calls/' + sid)])

    def test_the_person_is_told_in_words_on_their_own_channel(self):
        self.incoming(self.carrier())
        ((target, message),) = self.notes
        self.assertEqual(target, self.user.partner_id)
        self.assertEqual(message['title'], 'Ringing your phone')
        self.assertEqual(message['message'], '+%s, To Sales' % INBOUND_CALLER)
        self.assertFalse(self.told)

    def test_a_caller_nobody_can_read_says_so_and_the_number_stands_in_for_a_label(self):
        carrier = self.carrier()
        self.number.label = False
        sid = carrier.receive(OTHER_CONFIG_NUMBER, caller='anonymous')
        self.assertIn('<dial ', self.after_hold(script_fetch(sid, OTHER_CONFIG_NUMBER)))
        self.assertEqual(self.notes[0][1]['message'], 'Unknown caller, To ' + ON_LINE)
        self.assertFalse(self.row(sid).caller)
        self.assertEqual(self.env['connect.call'].search([('apidaze_inbound_id', '=', self.row(sid).id)]).direction,
                         'incoming')

    def test_the_script_holds_nothing_a_stranger_could_reuse(self):
        colleague = new_test_user(self.env, login='inbound_colleague', groups='base.group_user,connect.group_user')
        make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': colleague.id, 'endpoint_type': 'sipaccount',
            'identity': 'colleague5074@sip.connect.invalid', 'caller_id': CALLER, 'approved': True})
        sid, script = self.incoming(self.carrier())
        for private in (BEARER, sid, INBOUND_CALLER, 'colleague5074', 'http', 'Sales', 'synthetic'):
            self.assertNotIn(private, script)

    def test_a_number_with_a_plus_is_the_same_number_and_ten_digits_is_not_guessed(self):
        self.assertEqual(inbound_number(OTHER_CONFIG_NUMBER), ON_LINE)
        self.assertEqual(inbound_number(ON_LINE), ON_LINE)
        for bad in ('2025550199', ' 12025550199', '1', 'n' * 43, None, 12025550199, '+0202555019', '1' * 16):
            self.assertIsNone(inbound_number(bad))
        carrier = self.carrier()
        sid = carrier.receive(OTHER_CONFIG_NUMBER)
        self.assertEqual(self.fetch(script_fetch(sid, '2025550199')), xml())
        self.assertFalse(carrier.requests)
        self.assertIn('<dial ', self.after_hold(script_fetch(sid, ON_LINE)))

    def test_a_get_that_shows_the_called_number_with_a_plus_says_the_call_is_live(self):
        carrier = self.carrier()
        sid = str(uuid4())
        with patch.object(carrier, '_get', return_value={
                'call_uuid': sid, 'dest': ON_LINE, 'callstate': 'ACTIVE', 'cid_num': '+' + INBOUND_CALLER}):
            script = self.after_hold(script_fetch(sid, OTHER_CONFIG_NUMBER))
        self.assertEqual([child.tag for child in fromstring(script).find('./work/dial')], ['sipaccount'])
        self.assertTrue(self.row(sid))

    def test_it_dials_once_and_a_refetch_asks_nothing(self):
        carrier = self.carrier()
        sid, script = self.incoming(carrier)
        self.assertIn('<dial ', script)
        for _unused in range(5):
            self.assertEqual(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER)), xml())
        self.assertEqual(len(carrier.sent('GET')), 1)
        self.assertEqual(len(self.notes), 1)

    def test_a_claimed_ending_is_written_down_and_decides_nothing(self):
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        self.assertEqual(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER, bridge_status='SUCCESS')), xml())
        self.assertEqual(self.row(sid).untrusted_ending, 'SUCCESS')
        self.assertEqual(self.row(sid).state, 'open')
        self.assertEqual(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER, bridge_status='BUSY')), xml())
        self.assertEqual(self.row(sid).untrusted_ending, 'SUCCESS')

    def test_a_first_fetch_that_claims_an_ending_never_dials(self):
        carrier = self.carrier()
        sid, script = self.incoming(carrier, exiting='true')
        self.assert_nothing_happened(script, sid)
        self.assertFalse(carrier.requests)

    # Forged, unverified and unknown
    def test_a_forged_session_is_held_then_hung_up_on(self):
        """A session the carrier never had reads absent after its hold: it is refused there, and nobody is rung."""
        carrier = self.carrier()
        sid = str(uuid4())
        params = script_fetch(sid, OTHER_CONFIG_NUMBER)
        self.assertTrue(self.held(self.fetch(params)))
        self.assert_nothing_happened(self.fetch(params), sid)
        self.assertEqual([request.path for request in carrier.sent('GET')], ['calls/' + sid])
        self.assertEqual(self.row(sid).ending, 'refused')
        self.assert_nothing_happened(self.fetch(params), sid)
        self.assertEqual(len(carrier.sent('GET')), 1)

    def test_a_malformed_session_asks_nothing(self):
        carrier = self.carrier()
        for sid in ('not-a-uuid', '', 'x' * 36):
            self.assert_nothing_happened(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER)))
        self.assert_nothing_happened(self.fetch({'destination_number': OTHER_CONFIG_NUMBER}))
        self.assertFalse(carrier.requests)

    def test_a_bad_bearer_asks_nothing(self):
        carrier = self.carrier()
        sid = carrier.receive(OTHER_CONFIG_NUMBER)
        for bearer in ('x' * 43, 'short', ''):
            script = self.intents._callback(self.config.id, bearer, script_fetch(sid, OTHER_CONFIG_NUMBER))
            self.assert_nothing_happened(script, sid)
        self.assertFalse(carrier.requests)

    def test_a_number_on_no_application_or_on_another_one_asks_nothing(self):
        other_user = new_test_user(self.env, login='inbound_other', groups='base.group_user,connect.group_user')
        other, _endpoint = build_line(self.env, other_user, bearer='c' * 43, api_key='other-app')
        self.numbers._apply_listed(other, ['+12025550197'])
        self.numbers.search([('config_id', '=', other.id)]).user_ids = other_user
        carrier = self.carrier()
        for called in ('12025550197', '12025550196'):
            with self.subTest(called=called):
                sid, script = self.incoming(carrier, called)
                self.assert_nothing_happened(script, sid)
        self.assertFalse(carrier.requests)

    def test_a_call_the_carrier_says_went_elsewhere_is_a_bare_hangup(self):
        carrier = self.carrier()
        # On this application and assigned, but the carrier says this call went to another number.
        sid = carrier.receive(OTHER_CONFIG_NUMBER)
        self.assert_nothing_happened(self.after_hold(script_fetch(sid, SECOND_ON_LINE[1:])), sid)
        self.assertEqual(len(carrier.sent('GET')), 1)

    def test_a_get_that_does_not_say_this_call_is_live_is_a_bare_hangup(self):
        carrier = self.carrier()
        cases = {
            'not live': lambda sid: {'call_uuid': sid, 'dest': OTHER_CONFIG_NUMBER, 'callstate': 'HANGUP'},
            'no state': lambda sid: {'call_uuid': sid, 'dest': OTHER_CONFIG_NUMBER},
            'another call': lambda sid: {'call_uuid': str(uuid4()), 'dest': OTHER_CONFIG_NUMBER, 'callstate': 'ACTIVE'},
            'a list': lambda sid: [{'call_uuid': sid, 'dest': OTHER_CONFIG_NUMBER, 'callstate': 'ACTIVE'}],
        }
        for name, answer in cases.items():
            with self.subTest(name=name):
                sid = str(uuid4())
                with patch.object(carrier, '_get', return_value=answer(sid)):
                    self.assert_nothing_happened(self.after_hold(script_fetch(sid, OTHER_CONFIG_NUMBER)), sid)
                self.assertEqual(self.row(sid).ending, 'refused')
        # A GET that answers nothing neither confirms the call nor says it is gone: the stored route answers.
        sid = str(uuid4())
        with patch.object(carrier, '_get', return_value=None):
            self.assert_stored(self.after_hold(script_fetch(sid, OTHER_CONFIG_NUMBER)), sid)

    def test_a_leaked_bearer_with_a_guessed_number_returns_no_staff_number(self):
        carrier = self.carrier()
        staff = ENDPOINT[1:]
        guesses = [script_fetch(str(uuid4()), called)
                   for called in (OTHER_CONFIG_NUMBER, ON_LINE, SECOND_ON_LINE, staff, '+' + staff, '12025559999')]
        # The session of a real outbound call on this application, with a number that is on it.
        self.place()
        guesses += [script_fetch(carrier.last_sid, OTHER_CONFIG_NUMBER), script_fetch(carrier.last_sid, staff)]
        for params in guesses:
            with self.subTest(params=params):
                script = self.after_hold(params)
                self.assertTrue(script == xml() or self.held(script), script)
                self.assertNotIn(staff, script)
        self.assertFalse(self.rows.search_count(RANG))
        self.assertFalse(self.notes)
        self.assertFalse(self.intent().sid)

    def test_an_outbound_call_already_named_is_never_rung_as_an_incoming_one(self):
        carrier = self.carrier()
        self.place()
        self.assertIn('<dial ', self.dial(carrier.fetches()[0]))
        before = len(carrier.sent('GET'))
        record = carrier.calls[carrier.last_sid]['record']
        record['dest'] = OTHER_CONFIG_NUMBER
        self.assertEqual(self.fetch(script_fetch(carrier.last_sid, OTHER_CONFIG_NUMBER)), xml())
        self.assertEqual(len(carrier.sent('GET')), before)

    def test_a_stale_nonce_is_not_a_candidate(self):
        carrier = self.carrier()
        sid = carrier.receive(OTHER_CONFIG_NUMBER)
        self.assert_nothing_happened(self.fetch(script_fetch(sid, 'n' * 43)), sid)
        self.assertFalse(carrier.requests)

    def test_the_rate_limit_comes_before_the_carrier(self):
        carrier = self.carrier()
        with patch('odoo.addons.connect_apidaze.models.config.time.time', return_value=1000000 * 60):
            self.env.cr.execute('UPDATE connect_apidaze_config SET script_get_count=%s, script_get_minute=%s '
                                'WHERE id=%s', [SCRIPT_GETS_PER_MINUTE, 1000000, self.config.id])
            sid, script = self.incoming(carrier)
        self.assert_nothing_happened(script, sid)
        self.assertFalse(carrier.requests)

    def test_a_flood_of_guesses_costs_one_count_each_and_asks_nothing(self):
        carrier = self.carrier()
        with patch('odoo.addons.connect_apidaze.models.config.time.time', return_value=1000000 * 60):
            for _unused in range(5):
                self.assertTrue(self.held(self.fetch(script_fetch(str(uuid4()), OTHER_CONFIG_NUMBER))))
        self.assertFalse(carrier.requests or self.notes)
        self.env.cr.execute('SELECT script_get_count FROM connect_apidaze_config WHERE id=%s', [self.config.id])
        self.assertEqual(self.env.cr.fetchone()[0], 5)

    # Who rings
    def assert_no_ring_and_no_get(self, carrier):
        sid, script = self.incoming(carrier)
        self.assert_nothing_happened(script, sid)
        self.assertFalse(carrier.requests)

    def person_now_elsewhere(self):
        elsewhere = self.env['res.company'].create({'name': 'Inbound Moved'})
        self.user.write({'company_ids': [(4, elsewhere.id)], 'company_id': elsewhere.id})
        self.user.write({'company_ids': [(3, self.config.company_id.id)]})

    def test_authority_is_read_before_the_carrier_is_asked(self):
        carrier = self.carrier()
        tools = self.env['connect.user.tool'].search([('tool_id', '=', self.config.tool_id.id)])
        revocations = {
            'nobody assigned': lambda: self.number.write({'user_ids': [(5,)]}),
            'not listed': lambda: self.numbers._apply_listed(self.config, [SECOND_ON_LINE]),
            'phone not approved': lambda: self.endpoint.write({'approved': False}),
            'line taken away': lambda: tools.write({'role': 'backup'}),
            'application off': lambda: self.config.write({'enabled': False}),
            'not connected': lambda: self.config.write({'script_readback_hash': False}),
            'phone archived': lambda: self.endpoint.write({'active': False}),
            'account archived': lambda: self.user.write({'active': False}),
            'out of Connect': lambda: self.user.write({'group_ids': [(3, self.env.ref('connect.group_user').id)]}),
            'out of the company': self.person_now_elsewhere,
        }
        for name, revoke in revocations.items():
            with self.subTest(name=name), self.env.cr.savepoint() as savepoint:
                revoke()
                self.env.flush_all()
                self.assert_no_ring_and_no_get(carrier)
                savepoint.rollback()
                self.env.invalidate_all()

    def test_authority_lost_while_the_carrier_answers_stops_the_dial(self):
        for name, revoke in {
            'phone': lambda: self.endpoint.write({'approved': False}),
            'number': lambda: self.number.write({'user_ids': [(5,)]}),
            'bearer': lambda: self.config.write({'callback_hash': 'f' * 64, 'script_readback_hash': 'f' * 64}),
        }.items():
            with self.subTest(name=name), self.env.cr.savepoint() as savepoint:
                carrier = self.carrier()
                self.during_get(carrier, revoke)
                sid, script = self.incoming(carrier)
                self.assert_nothing_happened(script, sid)
                carrier.stop()
                savepoint.rollback()
                self.env.invalidate_all()

    def test_calling_turned_off_during_the_first_answer_still_rings(self):
        carrier = self.carrier()
        self.during_get(carrier, lambda: self.config.write({'dial_enabled': False}))
        sid, script = self.incoming(carrier)
        self.assertIn('<dial ', script)
        self.assertTrue(self.row(sid))

    def test_it_rings_one_person_the_first_who_can_take_it(self):
        first = new_test_user(self.env, login='inbound_first', groups='base.group_user,connect.group_user')
        self.assertGreater(first.id, self.user.id)
        self.env['connect.user'].create({'user': first.id})
        self.number.write({'user_ids': [(6, 0, (self.user | first).ids)]})
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        self.assertEqual(self.row(sid).user_id, self.user)
        self.assertEqual(len(self.notes), 1)
        # The first has no phone now, and the other holds no line, so nobody can take it.
        self.endpoint.write({'approved': False})
        sid, script = self.incoming(carrier)
        self.assertEqual(script, xml())
        self.assertFalse(self.row(sid))

    def test_a_person_with_two_sip_phones_is_skipped(self):
        carrier = self.carrier()
        second = make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': self.user.id, 'endpoint_type': 'sipaccount',
            'identity': 'second5075@sip.connect.invalid', 'caller_id': CALLER, 'approved': True})
        self.assert_no_ring_and_no_get(carrier)
        second.unlink()
        sid, script = self.incoming(carrier)
        self.assertIn('<sipaccount>', script)
        self.assertTrue(self.row(sid))

    # The history
    def test_the_history_gets_an_incoming_call_only_once_verified(self):
        carrier = self.carrier()
        forged = str(uuid4())
        self.fetch(script_fetch(forged, OTHER_CONFIG_NUMBER))
        self.assertFalse(self.env['connect.channel'].search_count([('sid', '=', forged)]))
        sid, _script = self.incoming(carrier)
        channel = self.env['connect.channel'].search([('sid', '=', sid)])
        call = channel.call
        self.assertEqual(channel.apidaze_inbound_id, self.row(sid))
        self.assertEqual((call.direction, call.status), ('incoming', 'in-progress'))
        self.assertEqual(call.apidaze_inbound_id, self.row(sid))
        self.assertIn(self.user, call.called_users)
        self.assertEqual(call._widget_tool(), self.config.tool_id)
        self.assertFalse(call.apidaze_intent_id)

    def test_a_history_failure_leaves_the_ring_and_the_next_look_retries(self):
        carrier = self.carrier()
        with patch.object(type(self.env['connect.call']), 'process_call_event', return_value=False):
            sid, script = self.incoming(carrier)
        self.assertIn('<dial ', script)
        self.assertFalse(self.row(sid).ledger_done)
        del carrier.calls[sid]
        self.rows._cron_look()
        self.assertTrue(self.row(sid).ledger_done)
        self.assertEqual(self.env['connect.channel'].search([('sid', '=', sid)]).call.status, 'completed')

    # What runs on its own
    def test_only_an_absent_get_closes_it(self):
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        self.rows._cron_look()
        self.assertEqual(self.row(sid).state, 'open')
        self.assertFalse(carrier.sent('DELETE'))
        del carrier.calls[sid]
        self.intents._cron_poll_calls()
        row = self.row(sid)
        self.assertEqual((row.state, row.ending, row.ledger_done), ('closed', 'gone', True))
        self.assertTrue(row.ended_at)
        self.assertEqual(self.env['connect.channel'].search([('sid', '=', sid)]).call.status, 'completed')

    def test_past_its_deadline_it_is_asked_to_end_and_a_delete_alone_closes_nothing(self):
        carrier = self.carrier('delete_not_propagating')
        sid, _script = self.incoming(carrier)
        self.rows._cron_look()
        self.assertFalse(carrier.sent('DELETE'))
        self.row(sid).deadline = self.ago(1)
        self.rows._cron_look()
        self.assertEqual([request.path for request in carrier.sent('DELETE')], ['calls/' + sid])
        self.assertEqual(self.row(sid).state, 'open')

    def test_a_call_with_legs_nobody_can_verify_stays_open_and_is_still_ended(self):
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        carrier.add_child(sid)
        with patch('odoo.addons.connect_apidaze.tools.wire.CHILD_UUID', None):
            self.row(sid).deadline = self.ago(1)
            self.rows._cron_look()
        self.assertEqual(self.row(sid).state, 'open')
        self.assertEqual([request.path for request in carrier.sent('DELETE')], ['calls/' + sid])

    def test_the_watchdog_closes_what_cannot_be_confirmed_asking_nothing(self):
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        asked = len(carrier.requests)
        self.row(sid).deadline = self.ago(WATCHDOG_GRACE - 60)
        self.intents._cron_watch_calls()
        self.assertEqual(self.row(sid).state, 'open')
        self.row(sid).deadline = self.ago(WATCHDOG_GRACE + 60)
        self.intents._cron_watch_calls()
        row = self.row(sid)
        self.assertEqual((row.state, row.ending, row.ledger_done), ('closed', 'unconfirmed', True))
        self.assertEqual(len(carrier.requests), asked)
        self.assertEqual(self.env['connect.channel'].search([('sid', '=', sid)]).call.status, 'failed')

    def test_a_copy_leaves_the_carrier_alone(self):
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        asked = len(carrier.requests)
        del carrier.calls[sid]
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', 'True')
        self.intents._cron_poll_calls()
        self.intents._cron_watch_calls()
        self.assertEqual(self.row(sid).state, 'open')
        self.assertEqual(len(carrier.requests), asked)

    def test_a_look_that_fails_stays_open_and_stops_only_itself(self):
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.apidaze.%s.secret' % self.config.customer_identity, '')
        del carrier.calls[sid]
        self.rows._cron_look()
        self.assertEqual(self.row(sid).state, 'open')

    def test_an_open_call_holds_the_credentials_and_the_connection(self):
        self.incoming(self.carrier())
        self.assertTrue(self.config._has_open_intents())
        admin = new_test_user(self.env, login='inbound_admin',
                              groups='base.group_user,connect.group_user,base.group_system')
        with self.assertRaises(ValidationError):
            self.config.with_user(admin)._store_credentials(secret='replacement')

    # Who can see it
    def test_only_an_administrator_reads_it_and_nobody_writes_it(self):
        sid, _script = self.incoming(self.carrier())
        row = self.row(sid)
        plain = self.rows.with_user(self.user)
        with self.assertRaises(AccessError):
            plain.browse(row.id).read(['caller'])
        admin = new_test_user(self.env, login='inbound_reader',
                              groups='base.group_user,connect.group_user,base.group_system')
        self.assertTrue(self.rows.with_user(admin).browse(row.id).read(['caller']))
        with self.assertRaises(AccessError):
            self.rows.with_user(admin).browse(row.id).write({'caller': False})
        with self.assertRaises(AccessError):
            self.rows.with_user(admin).create({'sid': str(uuid4())})
        with self.assertRaises(AccessError):
            self.rows.with_user(admin).browse(row.id).unlink()

    def test_another_company_does_not_see_it(self):
        sid, _script = self.incoming(self.carrier())
        elsewhere = self.env['res.company'].create({'name': 'Inbound Elsewhere'})
        admin = new_test_user(self.env, login='inbound_elsewhere', company_id=elsewhere.id,
                              company_ids=[(6, 0, elsewhere.ids)], groups='base.group_user,base.group_system')
        self.assertFalse(self.rows.with_user(admin).search([('sid', '=', sid)]))
