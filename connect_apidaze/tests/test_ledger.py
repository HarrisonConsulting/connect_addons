"""What a call leaves in the core ledger. Times are Connect's clock, and labelled so."""
from unittest.mock import patch

from odoo.tests import tagged

from ..tools.policy import script_ending
from .call_case import CallCase
from .fixtures import script_fetch


@tagged('post_install', '-at_install')
class TestLedger(CallCase):
    def core_call(self, sid):
        return self.env['connect.channel'].sudo().search([('sid', '=', sid)]).call

    def test_a_dial_starts_the_clock_and_a_verified_end_stops_it(self):
        carrier = self.dialing()
        rec = self.intent()
        self.assertTrue(rec.answered_at)
        sid = carrier.last_sid
        carrier.calls.clear()
        rec.answered_at = self.ago(75)
        self.intents._cron_poll_calls()
        self.assertEqual((rec.state, rec.ending), ('completed', 'gone'))
        self.assertTrue(rec.ledger_done)
        self.assertEqual(rec._clock_seconds(), int((rec.ended_at - rec.answered_at).total_seconds()))
        call = self.core_call(sid)
        self.assertEqual(call.status, 'completed')
        self.assertGreaterEqual(call.duration, 75)
        self.assertLess(call.duration, 85)
        self.assertEqual(call.apidaze_clock_started, rec.answered_at)
        self.assertEqual(call.apidaze_clock_ended, rec.ended_at)
        self.assertEqual(call.apidaze_ending, 'gone')

    def test_the_duration_never_changes_after_the_end(self):
        carrier = self.dialing()
        rec = self.intent()
        sid = carrier.last_sid
        carrier.calls.clear()
        rec.answered_at = self.ago(30)
        self.intents._cron_poll_calls()
        rec.ended_at = self.ago(1)
        self.assertEqual(rec._clock_seconds(), int((rec.ended_at - rec.answered_at).total_seconds()))
        rec._emit()  # Already written.
        self.assertGreaterEqual(self.core_call(sid).duration, 30)

    def test_every_leg_carries_the_clock(self):
        carrier = self.dialing()
        rec = self.intent()
        child = carrier.add_child()
        rec.write({'answered_at': self.ago(20), 'children': [child], 'ended_at': self.ago(0),
                   'state': 'completed', 'ending': 'gone'})
        rec._emit()
        channels = self.env['connect.channel'].sudo().search([('sid', 'in', [carrier.last_sid, child])])
        self.assertEqual(len(channels), 2)
        for channel in channels:
            self.assertGreaterEqual(channel.duration, 20)
            self.assertEqual(channel.status, 'completed')

    def test_the_in_progress_row_carries_the_clock_so_far(self):
        carrier = self.dialing()
        rec = self.intent()
        rec.answered_at = self.ago(50)
        self.intents._cron_poll_calls()
        call = self.core_call(carrier.last_sid)
        self.assertEqual(call.status, 'in-progress')
        self.assertGreaterEqual(call.duration, 50)
        self.assertFalse(rec.ledger_done)

    def test_a_claimed_ending_never_sets_the_status_or_the_words(self):
        for word in ('BUSY', 'NOANSWER', 'FAILED', 'SUCCESS'):
            with self.subTest(word=word):
                self.key = (word + 'k' * 43)[:43]
                carrier = self.dialing()
                nonce = carrier.calls[carrier.last_sid]['record']['dest']
                sid = carrier.last_sid
                self.fetch(script_fetch(sid, nonce, bridge_status=word))
                carrier.calls.clear()
                self.intents._cron_poll_calls()
                call = self.core_call(sid)
                self.assertEqual(call.status, 'completed')
                self.assertEqual(call.apidaze_untrusted_ending, word)
                self.assertEqual(self.words()[-1], ('ended', 'normal'))

    def test_a_call_told_to_end_before_it_dialed_is_not_a_completed_call(self):
        carrier = self.carrier()
        self.place()
        nonce = carrier.calls[carrier.last_sid]['record']['dest']
        sid = carrier.last_sid
        self.fetch(script_fetch(sid, nonce, exiting='true'))
        self.assertEqual(self.settings._apidaze_end_call(self.key)['state'], 'completed')
        call = self.core_call(sid)
        self.assertEqual(call.status, 'canceled')
        self.assertEqual(call.duration, 0)
        self.assertEqual(call.apidaze_untrusted_ending, script_ending({'exiting': 'true'}))

    def test_an_unconfirmed_call_is_a_failed_row_that_says_so(self):
        carrier = self.dialing('delete_not_propagating')
        rec = self.intent()
        rec.write({'answered_at': self.ago(3000), 'deadline': self.ago(1000), 'expires': self.ago(2000)})
        self.intents._cron_watch_calls()
        self.assertEqual((rec.state, rec.ending), ('completed', 'unconfirmed'))
        call = self.core_call(carrier.last_sid)
        self.assertEqual((call.status, call.has_error, call.error_code), ('failed', True, 'unconfirmed'))
        self.assertEqual(call.apidaze_ending, 'unconfirmed')
        self.assertTrue(rec.ledger_done)

    def test_a_failed_ledger_write_is_retried_and_writes_one_call(self):
        carrier = self.dialing()
        sid = carrier.last_sid
        carrier.calls.clear()
        with self.assertLogs('odoo.addons.connect_apidaze.models.intent', 'WARNING'):
            with patch.object(type(self.intents), '_emit', side_effect=RuntimeError('ledger')):
                self.intents._cron_poll_calls()
        rec = self.intent()
        self.assertEqual(rec.state, 'completed')
        self.assertFalse(rec.ledger_done)
        self.assertEqual((rec.ledger_attempts, rec.ledger_waiting), (1, True))
        self.intents._cron_poll_calls()
        self.intents._cron_replay_ledger()
        self.assertFalse(rec.ledger_done)
        rec.ledger_retry_at = self.ago(1)
        self.intents._cron_replay_ledger()
        self.assertTrue(rec.ledger_done)
        self.assertEqual(len(self.env['connect.channel'].sudo().search([('sid', '=', sid)]).call), 1)
        posts = len(carrier.sent('POST'))
        self.intents._cron_poll_calls()
        self.assertEqual(len(carrier.sent('POST')), posts)

    def test_an_old_failed_write_stops_being_retried(self):
        carrier = self.dialing()
        carrier.calls.clear()
        with patch.object(type(self.intents), '_emit', side_effect=RuntimeError('ledger')):
            self.intents._cron_poll_calls()
        rec = self.intent()
        rec.ended_at = self.ago(25 * 3600)
        self.intents._cron_poll_calls()
        self.assertFalse(rec.ledger_done)

    def test_a_call_nobody_named_leaves_no_row(self):
        self.carrier()
        self.place()
        rec = self.intent()
        rec.expires = self.ago(120)
        self.intents._cron_watch_calls()
        self.assertEqual((rec.state, rec.ending), ('completed', 'never_named'))
        self.assertFalse(self.env['connect.channel'].sudo().search_count([('apidaze_intent_id', '=', rec.id)]))

    def test_the_labels_say_whose_clock_this_is(self):
        for name in ('apidaze_clock_started', 'apidaze_clock_ended'):
            field = self.env['connect.call']._fields[name]
            self.assertIn("Connect's clock", field.string)
            self.assertIn("Connect's clock", field.help)
        arch = self.env.ref('connect_apidaze.view_connect_call_form_clock').arch
        self.assertIn("Carrier clock", arch)
        self.assertIn("base.group_no_one", arch)

    def test_a_person_can_read_the_clock_on_their_own_call(self):
        carrier = self.dialing()
        rec = self.intent()
        sid = carrier.last_sid
        carrier.calls.clear()
        self.intents._cron_poll_calls()
        call = self.core_call(sid).with_user(self.user)
        self.assertEqual(call.read(['apidaze_clock_ended'])[0]['apidaze_clock_ended'], rec.ended_at)
