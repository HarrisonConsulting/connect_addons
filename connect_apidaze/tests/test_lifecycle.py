"""One call's life from the script fetch's side. Every carrier answer comes from the fake.

These say what Connect does with each possible answer, which is why nothing here trusts an
ending it is told.
"""
from unittest.mock import MagicMock, patch
from uuid import uuid4

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import tagged

from ..tools import client as client_module
from ..tools.client import SCRIPT_GET_BUDGET, Client, ProviderError
from ..tools.policy import (DEADLINE_GRACE, SCRIPT_GETS_PER_MINUTE, STAGE_FETCHES, UNREADABLE_ENDING,
                            script_ending, xml)
from .call_case import CallCase
from .fixtures import script_fetch


@tagged('post_install', '-at_install')
class TestLifecycle(CallCase):
    # Endings a fetch claims
    def test_an_ending_on_a_refetch_is_written_down_and_is_not_an_ending(self):
        for word in ('SUCCESS', 'BUSY', 'NOANSWER'):
            with self.subTest(word=word):
                self.key = (word + 'k' * 43)[:43]
                carrier = self.dialing()
                self.told.clear()
                nonce = carrier.calls[carrier.last_sid]['record']['dest']
                self.assertEqual(self.fetch(script_fetch(carrier.last_sid, nonce, bridge_status=word)), xml())
                rec = self.intent()
                self.assertEqual(rec.untrusted_ending, word)
                self.assertEqual((rec.state, rec.stop, rec.ending, rec.ended_at), ('dialing', False, False, False))
                self.assertEqual(self.told, [])
                self.assertEqual(self.settings._apidaze_end_call(self.key)['state'], 'completed')

    def test_an_ending_asks_for_a_sooner_look_and_no_carrier_request(self):
        carrier = self.dialing()
        gets = len(carrier.sent('GET'))
        nonce = carrier.calls[carrier.last_sid]['record']['dest']
        cron = self.env.ref('connect_apidaze.cron_poll_calls').sudo()
        before = self.env['ir.cron.trigger'].sudo().search_count([('cron_id', '=', cron.id)])
        self.fetch(script_fetch(carrier.last_sid, nonce, exiting='true'))
        self.assertEqual(self.intent().untrusted_ending, 'exiting')
        self.assertEqual(self.env['ir.cron.trigger'].sudo().search_count([('cron_id', '=', cron.id)]), before + 1)
        self.assertEqual(len(carrier.sent('GET')), gets)

    def test_only_the_first_claimed_ending_stays(self):
        carrier = self.dialing()
        nonce = carrier.calls[carrier.last_sid]['record']['dest']
        for word in ('BUSY', 'ANSWER'):
            self.fetch(script_fetch(carrier.last_sid, nonce, bridge_status=word))
        self.assertEqual(self.intent().untrusted_ending, 'BUSY')

    def test_another_sessions_ending_is_not_written_down(self):
        carrier = self.dialing()
        nonce = carrier.calls[carrier.last_sid]['record']['dest']
        self.fetch(script_fetch(str(uuid4()), nonce, bridge_status='BUSY'))
        self.assertFalse(self.intent().untrusted_ending)

    def test_an_ending_on_a_first_fetch_never_dials_and_ends_the_call(self):
        carrier = self.carrier()
        self.place()
        nonce = carrier.calls[carrier.last_sid]['record']['dest']
        self.assertEqual(self.fetch(script_fetch(carrier.last_sid, nonce, bridge_status='ANSWER')), xml())
        rec = self.intent()
        self.assertEqual((rec.state, rec.stop, rec.sid), ('cancel_pending', True, carrier.last_sid))
        self.assertEqual(rec.untrusted_ending, 'ANSWER')
        self.assertFalse(rec.answered_at)

    def test_an_ending_on_a_forged_first_fetch_stops_the_dial_and_records_nothing(self):
        carrier = self.carrier()
        self.place()
        nonce = carrier.calls[carrier.last_sid]['record']['dest']
        self.assertEqual(self.fetch(script_fetch(str(uuid4()), nonce, bridge_status='ANSWER')), xml())
        rec = self.intent()
        self.assertFalse(rec.untrusted_ending)
        self.assertFalse(rec.sid)
        self.assertEqual(self.fetch(carrier.fetches()[0]), xml())
        self.assertEqual(rec.state, 'cancel_pending')

    def test_what_a_fetch_says_is_kept_only_in_a_safe_form(self):
        for params, expected in (
                ({}, ''), ({'exiting': ''}, ''), ({'exiting': 'true'}, 'exiting'),
                ({'bridge_status': 'NO_ANSWER'}, 'NO_ANSWER'),
                ({'bridge_status': '<script>'}, UNREADABLE_ENDING),
                ({'bridge_status': 'x' * 33}, UNREADABLE_ENDING),
                ({'bridge_status': ['x']}, UNREADABLE_ENDING),
                ({'bridge_status': 'BUSY', 'exiting': 'true'}, 'BUSY')):
            with self.subTest(params=params):
                self.assertEqual(script_ending(params), expected)

    # The fetch rule, per stage
    def test_each_stage_gets_its_own_three_fetches(self):
        carrier = self.carrier('non_json')
        self.place()
        first = carrier.fetches()[0]
        for _unused in range(STAGE_FETCHES + 2):
            self.assertEqual(self.fetch(first), xml())
        self.assertEqual(len(carrier.sent('GET')), STAGE_FETCHES)
        self.assertEqual(self.intent().stage_fetches, {'first': STAGE_FETCHES})
        # Used up while the carrier was down, and the live call can still be named once it is up.
        carrier.mode = type(carrier.mode)()
        self.assertEqual(self.fetch(first), xml())
        self.assertFalse(self.intent().sid)
        self.intent().expires = self.ago(1)
        self.assertEqual(self.fetch(first), xml())
        rec = self.intent()
        self.assertEqual((rec.sid, rec.state), (carrier.last_sid, 'cancel_pending'))
        self.assertEqual(rec.stage_fetches, {'first': STAGE_FETCHES, 'late': 1})

    def test_late_fetches_are_bounded_too(self):
        carrier = self.carrier('non_json')
        self.place()
        self.intent().expires = self.ago(1)
        for _unused in range(STAGE_FETCHES + 2):
            self.fetch(carrier.fetches()[0])
        self.assertEqual(len(carrier.sent('GET')), STAGE_FETCHES)

    def test_a_named_call_waiting_to_be_answered_has_its_own_stage_then_dials(self):
        carrier = self.carrier()
        self.place()
        carrier.calls[carrier.last_sid]['record']['callstate'] = 'RINGING'
        first = carrier.fetches()[0]
        self.assertEqual(self.fetch(first), xml())
        self.assertEqual(self.intent().sid, carrier.last_sid)
        self.assertEqual(self.intent().state, 'unknown')
        carrier.calls[carrier.last_sid]['record']['callstate'] = 'ACTIVE'
        # Answered at last: the next fetch dials.
        self.assertIn('<dial ', self.fetch(first))
        self.assertEqual(self.intent().stage_fetches, {'first': 1, 'answer': 1})

    def test_stage_limit_on_answer_stops_the_gets(self):
        carrier = self.carrier()
        self.place()
        carrier.calls[carrier.last_sid]['record']['callstate'] = 'RINGING'
        for _unused in range(STAGE_FETCHES + 3):
            self.fetch(carrier.fetches()[0])
        self.assertEqual(len(carrier.sent('GET')), 1 + STAGE_FETCHES)

    # What can change while the carrier answers
    def test_a_cancel_during_the_get_stops_the_dial(self):
        carrier = self.carrier()
        self.place()
        self.during_get(carrier, lambda: self.settings._apidaze_end_call(self.key))
        self.assertEqual(self.fetch(carrier.fetches()[0]), xml())
        rec = self.intent()
        self.assertEqual((rec.state, rec.stop, rec.sid), ('cancel_pending', True, carrier.last_sid))
        self.assertFalse(rec.answered_at)

    def test_a_revocation_during_the_get_stops_the_dial(self):
        carrier = self.carrier()
        self.place()
        self.during_get(carrier, lambda: self.endpoint.write({'approved': False}))
        self.assertEqual(self.fetch(carrier.fetches()[0]), xml())
        self.assertNotEqual(self.intent().state, 'dialing')

    def test_a_rotated_bearer_during_the_get_stops_the_dial(self):
        carrier = self.carrier()
        self.place()
        self.during_get(carrier, lambda: self.config.write({'callback_hash': 'a' * 64}))
        self.assertEqual(self.fetch(carrier.fetches()[0]), xml())
        self.assertFalse(self.intent().sid)

    def test_a_second_fetch_that_lost_the_race_leaves_the_call_up(self):
        carrier = self.carrier()
        self.place()
        first = carrier.fetches()[0]
        scripts = []
        self.during_get(carrier, lambda: scripts.append(self.fetch(first)))
        scripts.append(self.fetch(first))
        self.assertEqual([script != xml() for script in scripts], [True, False])
        # The fetch that won dialed, and the loser left the call up.
        self.assertEqual(self.intent().state, 'dialing')
        self.assertFalse(self.intent().stop)

    def test_a_live_call_past_its_answer_window_is_left_up_by_a_refetch(self):
        carrier = self.dialing()
        self.intent().expires = self.ago(1)
        self.assertEqual(self.fetch(carrier.fetches()[0]), xml())
        rec = self.intent()
        self.assertEqual((rec.state, rec.stop), ('dialing', False))
        self.assertFalse(carrier.sent('DELETE'))

    def test_a_named_call_nobody_answered_is_fenced_once_its_window_closes(self):
        carrier = self.carrier()
        self.place()
        carrier.calls[carrier.last_sid]['record']['callstate'] = 'RINGING'
        self.fetch(carrier.fetches()[0])
        self.intent().expires = self.ago(1)
        gets = len(carrier.sent('GET'))
        self.assertEqual(self.fetch(carrier.fetches()[0]), xml())
        self.assertEqual(self.intent().state, 'cancel_pending')
        self.assertEqual(len(carrier.sent('GET')), gets)

    # The rate limit
    def set_count(self, config, count, minute=None):
        self.env.cr.execute('UPDATE connect_apidaze_config SET script_get_count=%s, script_get_minute=%s WHERE id=%s',
                            [count, int(1000000 if minute is None else minute), config.id])

    def test_the_limit_is_checked_before_any_get_and_fails_closed(self):
        carrier = self.carrier()
        self.place()
        with patch('odoo.addons.connect_apidaze.models.config.time.time', return_value=1000000 * 60):
            self.set_count(self.config, SCRIPT_GETS_PER_MINUTE)
            self.assertEqual(self.fetch(carrier.fetches()[0]), xml())
            self.assertFalse(carrier.sent('GET'))
            rec = self.intent()
            self.assertEqual((rec.state, rec.consumed, rec.stage_fetches or {}), ('unknown', False, {}))
        with patch('odoo.addons.connect_apidaze.models.config.time.time', return_value=1000001 * 60):
            self.assertIn('<dial ', self.fetch(carrier.fetches()[0]))
        self.assertEqual(len(carrier.sent('GET')), 1)

    def test_the_last_get_of_the_minute_is_allowed(self):
        carrier = self.carrier()
        self.place()
        with patch('odoo.addons.connect_apidaze.models.config.time.time', return_value=1000000 * 60):
            self.set_count(self.config, SCRIPT_GETS_PER_MINUTE - 1)
            self.assertIn('<dial ', self.fetch(carrier.fetches()[0]))

    def test_the_limit_is_per_application(self):
        self.config2 = self.config.copy({'name': 'Another', 'tool_id': self.config.tool_id.id,
                                         'application_hash': False})
        with patch('odoo.addons.connect_apidaze.models.config.time.time', return_value=1000000 * 60):
            self.set_count(self.config, SCRIPT_GETS_PER_MINUTE)
            self.assertFalse(self.config._script_get_allowed())
            self.assertTrue(self.config2._script_get_allowed())

    def test_nothing_is_asked_before_the_bearer_and_nonce_are_good(self):
        carrier = self.carrier()
        self.place()
        first = carrier.fetches()[0]
        self.assertEqual(self.intents._callback(self.config.id, 'x' * 43, first), xml())
        self.assertEqual(self.fetch(dict(first, destination_number='z' * 43)), xml())
        for bad in ('short', None, 7):
            self.assertEqual(self.fetch(dict(first, destination_number=bad)), xml())
            self.assertEqual(self.intents._callback(self.config.id, bad, first), xml())
        self.assertEqual(self.fetch(dict(first, session_id='not-a-uuid')), xml())
        self.assertFalse(carrier.sent('GET'))
        self.env.cr.execute('SELECT script_get_count FROM connect_apidaze_config WHERE id=%s', [self.config.id])
        self.assertFalse(self.env.cr.fetchone()[0])

    # GET budget
    def test_a_script_fetch_uses_the_short_budget_and_cleanup_does_not(self):
        with patch.object(Client, 'call', side_effect=ProviderError('unknown')) as call:
            carrier = self.carrier()
            self.place()
            budgets = []
            real = type(self.config)._client

            def spy(config, *args, **kwargs):
                client = real(config, *args, **kwargs)
                budgets.append(client._budget)
                return client
            with patch.object(type(self.config), '_client', spy):
                self.assertEqual(self.fetch(carrier.fetches()[0]), xml())
            self.assertEqual(budgets, [SCRIPT_GET_BUDGET])
            call.assert_called_once()

    def test_the_budget_reaches_the_request(self):
        session = MagicMock()
        session.__enter__.return_value = session
        response = session.request.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_content.return_value = [b'{', b'}']
        with patch.object(client_module.requests, 'Session', return_value=session):
            Client('key', 'secret', budget=SCRIPT_GET_BUDGET).call(str(uuid4()))
            self.assertEqual(session.request.call_args.kwargs['timeout'], (1, 2))
            Client('key', 'secret').call(str(uuid4()))
            self.assertEqual(session.request.call_args.kwargs['timeout'], (3, 10))

    def test_a_dripping_get_stops_at_the_short_wall(self):
        session = MagicMock()
        session.__enter__.return_value = session
        response = session.request.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_content.return_value = [b'{', b'}']
        with patch.object(client_module.requests, 'Session', return_value=session), \
                patch.object(client_module.time, 'monotonic', side_effect=[0, 3.5, 3.5, 3.5]):
            with self.assertRaises(ProviderError):
                Client('key', 'secret', budget=SCRIPT_GET_BUDGET).call(str(uuid4()))

    # What the browser is told
    def test_a_call_says_each_step_in_order_with_nothing_private(self):
        carrier = self.dialing()
        self.assertEqual(self.words(), [('calling', ''), ('first_leg_answered', '')])
        self.intents._cron_poll_calls()
        self.assertEqual(self.words()[-1], ('in_call', 'far_end_unknown'))
        self.intents._cron_poll_calls()
        self.assertEqual(self.words().count(('in_call', 'far_end_unknown')), 1)
        carrier.calls.clear()
        self.intents._cron_poll_calls()
        self.assertEqual(self.words()[-1], ('ended', 'normal'))
        for message in self.told:
            self.assertEqual(message['target'], 'connect_actions_%s' % self.user.id)
            self.assertEqual(set(message) - {'target'}, {'call_ref', 'line_key', 'state', 'reason_code', 'since'})
            self.assertEqual(message['call_ref'], self.key)
            self.assertEqual(message['line_key'], 'apidaze:%d' % self.config.id)

    def test_in_call_counts_from_pick_up(self):
        self.dialing()
        rec = self.intent()
        rec.answered_at = self.ago(40)
        self.intents._cron_poll_calls()
        self.assertEqual(self.told[-1]['since'], fields.Datetime.to_string(rec.answered_at))

    def test_a_lost_post_answer_says_so(self):
        self.carrier('post_blocks')
        self.place()
        self.assertEqual(self.words(), [('calling', ''), ('unknown', '')])
        self.assertEqual(self.intent().post_outcome, 'unknown')

    def test_an_acknowledged_post_says_nothing_more(self):
        self.carrier()
        self.place()
        self.assertEqual(self.words(), [('calling', '')])
        self.assertEqual(self.intent().post_outcome, 'acknowledged')

    def test_a_fetch_that_beat_a_lost_post_answer_is_not_contradicted(self):
        answered = []
        self.carrier('post_blocks', on_post=lambda carrier, sid: answered.append(self.fetch(carrier.fetches(sid)[0])))
        self.place()
        self.assertIn('<dial ', answered[0])
        # The call is already dialing, so the lost answer is not said.
        self.assertEqual(self.words(), [('calling', ''), ('first_leg_answered', '')])

    def test_a_call_refused_just_before_the_post_says_so(self):
        carrier = self.carrier()
        # The claim asks the application, so only the check right before the POST sees this.
        with patch.object(type(self.intents), '_destination_allowed', return_value=False):
            self.place()
        self.assertFalse(carrier.sent('POST'))
        self.assertEqual(self.words(), [('calling', ''), ('failed', '')])

    def test_cancel_with_no_named_call_says_it_may_ring(self):
        self.carrier()
        self.place()
        self.settings._apidaze_end_call(self.key)
        self.assertEqual(self.words()[-1], ('ended', 'own_phone_may_ring'))

    def test_a_cancel_the_carrier_will_not_confirm_says_so(self):
        self.dialing('delete_not_propagating')
        self.assertEqual(self.settings._apidaze_end_call(self.key)['state'], 'cancel_pending')
        self.assertEqual(self.words()[-1], ('unknown', ''))

    def test_a_cancel_the_carrier_confirms_says_ended(self):
        self.dialing()
        self.assertEqual(self.settings._apidaze_end_call(self.key)['state'], 'completed')
        self.assertEqual(self.words()[-1], ('ended', 'normal'))
        self.assertEqual(self.intent().ending, 'gone')

    # The deadline
    def test_the_deadline_adds_up_every_limit(self):
        self.config.write({'ring_limit': 20, 'answer_window': 50, 'talk_limit': 100})
        self.carrier()
        self.place()
        rec = self.intent()
        self.assertEqual((rec.deadline - rec.expires).total_seconds(), 20 + 100 + DEADLINE_GRACE)

    def test_the_deadline_uses_the_smaller_core_limit(self):
        self.env['ir.config_parameter'].sudo().set_param('connect.call_duration_limit', '10')
        self.carrier()
        self.place()
        rec = self.intent()
        self.assertEqual((rec.deadline - rec.expires).total_seconds(), self.config.ring_limit + 10 + DEADLINE_GRACE)

    def test_a_person_with_an_open_call_is_told_in_words(self):
        self.carrier()
        self.place()
        self.key = 'n' * 43
        with self.assertRaisesRegex(ValidationError, 'already have a call open'):
            self.place()
