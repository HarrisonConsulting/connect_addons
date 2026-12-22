"""What runs on its own. Every carrier answer comes from the fake."""
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tools.misc import file_open

from ..tools.client import ProviderError
from ..tools.parameters import SECRET, parameter_key
from ..tools.policy import NO_CALL_GRACE, WATCHDOG_GRACE, xml
from .call_case import CallCase

CRONS = {'cron_poll_calls': '_cron_poll_calls', 'cron_reap_calls': '_cron_reap_calls',
         'cron_watch_calls': '_cron_watch_calls'}


@tagged('post_install', '-at_install')
class TestCron(CallCase):
    def past_deadline(self):
        self.intent().write({'answered_at': self.ago(500), 'expires': self.ago(400), 'deadline': self.ago(1)})

    def past_watchdog(self):
        self.intent().write({'answered_at': self.ago(5000), 'expires': self.ago(4000),
                             'deadline': self.ago(WATCHDOG_GRACE + 1)})

    def forget_credentials(self):
        parameters = self.env['ir.config_parameter'].sudo()
        parameters.set_param(parameter_key(self.config.customer_identity, SECRET), False)

    def carrier_requests(self, carrier):
        return len(carrier.requests)

    # The records
    def test_the_crons_exist_are_on_and_call_real_methods(self):
        for name, method in CRONS.items():
            cron = self.env.ref('connect_apidaze.' + name).sudo()
            self.assertTrue(cron.active)
            self.assertEqual(cron.code, 'model.%s()' % method)
            self.assertEqual(cron.model_id.model, 'connect.apidaze.intent')
            self.assertTrue(callable(getattr(self.intents, method)))

    # Poller
    def test_the_poller_closes_a_call_only_when_the_carrier_says_it_is_gone(self):
        carrier = self.dialing()
        self.intents._cron_poll_calls()
        self.assertEqual(self.intent().state, 'dialing')
        self.assertFalse(carrier.sent('DELETE'))
        carrier.calls.clear()
        self.intents._cron_poll_calls()
        self.assertEqual((self.intent().state, self.intent().ending), ('completed', 'gone'))
        self.assertFalse(carrier.sent('DELETE'))

    def test_the_poller_treats_a_carrier_failure_as_no_answer(self):
        carrier = self.dialing()
        carrier.mode = type(carrier.mode)(non_json=True)
        self.intents._cron_poll_calls()
        self.assertEqual(self.intent().state, 'dialing')
        self.assertEqual(self.words().count(('ended', 'normal')), 0)

    def test_the_poller_keeps_a_call_whose_children_it_cannot_read(self):
        carrier = self.dialing('children_wrapped')
        carrier.calls[carrier.last_sid]['children'].append('x')
        self.intents._cron_poll_calls()
        self.assertEqual(self.intent().state, 'dialing')

    def test_with_the_child_names_unknown_a_child_keeps_the_call_open(self):
        # As in source today: nobody has seen a child leg.
        from ..tools import wire
        with patch.multiple(wire, CHILD_UUID=None, CHILD_PARENT=None):
            carrier = self.dialing('children_one')
            self.intents._cron_poll_calls()
            self.assertEqual(self.intent().state, 'dialing')
            self.past_deadline()
            self.intents._cron_reap_calls()
            self.assertEqual(self.intent().state, 'cancel_pending')
            self.assertEqual([r.path for r in carrier.sent('DELETE')], ['calls/' + carrier.last_sid])

    def test_the_poller_ignores_a_call_being_ended(self):
        carrier = self.dialing('delete_not_propagating')
        self.settings._apidaze_end_call(self.key)
        self.told.clear()
        gets = len(carrier.sent('GET'))
        self.intents._cron_poll_calls()
        self.assertEqual(len(carrier.sent('GET')), gets)
        self.assertEqual(self.told, [])

    def test_a_named_unanswered_call_that_is_gone_closes_with_no_in_call(self):
        carrier = self.carrier()
        self.place()
        carrier.calls[carrier.last_sid]['record']['callstate'] = 'RINGING'
        self.fetch(carrier.fetches()[0])
        self.intents._cron_poll_calls()
        self.assertNotIn(('in_call', 'far_end_unknown'), self.words())
        carrier.calls.clear()
        self.intents._cron_poll_calls()
        self.assertEqual(self.intent().state, 'completed')

    # Reaper
    def test_the_reaper_leaves_a_call_alone_before_its_deadline(self):
        carrier = self.dialing()
        self.intent().expires = self.ago(1)
        self.intents._cron_reap_calls()
        self.assertEqual(self.intent().state, 'dialing')
        self.assertFalse(carrier.sent('DELETE'))

    def test_the_reaper_ends_a_call_past_its_deadline(self):
        carrier = self.dialing()
        sid = carrier.last_sid
        self.past_deadline()
        self.intents._cron_reap_calls()
        self.assertEqual([r.path for r in carrier.sent('DELETE')], ['calls/' + sid])
        rec = self.intent()
        self.assertEqual((rec.state, rec.ending, rec.stop), ('completed', 'gone', True))
        self.assertEqual(rec.cleanup_receipts, {sid: 'absent'})

    def test_a_delete_alone_never_closes_a_call(self):
        carrier = self.dialing('delete_not_propagating')
        self.past_deadline()
        for _unused in range(3):
            self.intents._cron_reap_calls()
        rec = self.intent()
        self.assertEqual(rec.state, 'cancel_pending')
        self.assertEqual(len(carrier.sent('DELETE')), 3)
        self.assertEqual(self.words()[-1], ('unknown', ''))

    def test_the_reaper_finishes_a_slow_delete(self):
        self.dialing('absent_late_after_delete')
        self.past_deadline()
        self.assertEqual(self.reaped_states(3), ['cancel_pending', 'cancel_pending', 'completed'])

    def reaped_states(self, runs):
        states = []
        for _unused in range(runs):
            self.intents._cron_reap_calls()
            states.append(self.intent().state)
        return states

    def test_the_reaper_finishes_a_cancel_that_could_not_be_finished(self):
        carrier = self.dialing()
        carrier.mode = type(carrier.mode)(non_json=True)
        self.settings._apidaze_end_call(self.key)
        self.assertEqual(self.intent().state, 'cancel_pending')
        carrier.mode = type(carrier.mode)()
        self.intents._cron_reap_calls()
        self.assertEqual(self.intent().state, 'completed')

    def test_the_reaper_ends_a_named_call_nobody_answered_once_its_window_closes(self):
        carrier = self.carrier()
        self.place()
        carrier.calls[carrier.last_sid]['record']['callstate'] = 'RINGING'
        self.fetch(carrier.fetches()[0])
        self.intents._cron_reap_calls()
        self.assertFalse(carrier.sent('DELETE'))
        self.intent().expires = self.ago(1)
        self.intents._cron_reap_calls()
        self.assertEqual(len(carrier.sent('DELETE')), 1)
        self.assertEqual(self.intent().state, 'completed')

    def test_a_row_from_before_deadlines_is_reaped_an_hour_after_its_window(self):
        carrier = self.dialing()
        self.intent().write({'deadline': False, 'expires': self.ago(3500)})
        self.intents._cron_reap_calls()
        self.assertFalse(carrier.sent('DELETE'))
        self.intent().write({'expires': self.ago(3700)})
        self.intents._cron_reap_calls()
        self.assertEqual(len(carrier.sent('DELETE')), 1)

    # Watchdog: the one-open-call rule closes by itself
    def test_a_call_nobody_named_frees_the_person_after_its_window(self):
        carrier = self.carrier()
        self.place()
        self.intent().expires = self.ago(NO_CALL_GRACE - 5)
        self.intents._cron_watch_calls()
        self.assertEqual(self.intent().state, 'unknown')
        self.intent().expires = self.ago(NO_CALL_GRACE + 1)
        self.intents._cron_watch_calls()
        self.assertEqual((self.intent().state, self.intent().ending), ('completed', 'never_named'))
        self.assertEqual(self.words()[-1], ('failed', 'own_phone_no_answer'))
        self.assertFalse(carrier.sent('DELETE'))
        self.key = 'n' * 43
        self.place()
        self.assertEqual(len(carrier.sent('POST')), 2)

    def test_a_lost_post_answer_closes_without_saying_the_phone_did_not_answer(self):
        self.carrier('post_blocks')
        self.place()
        self.intent().expires = self.ago(NO_CALL_GRACE + 1)
        self.intents._cron_watch_calls()
        self.assertEqual(self.words()[-1], ('failed', 'unconfirmed'))

    def test_a_cancelled_call_nobody_named_closes_quietly(self):
        self.carrier()
        self.place()
        self.settings._apidaze_end_call(self.key)
        self.intent().expires = self.ago(NO_CALL_GRACE + 1)
        self.intents._cron_watch_calls()
        self.assertEqual(self.intent().state, 'completed')
        self.assertEqual(self.words()[-1], ('failed', 'unconfirmed'))

    def test_a_late_fetch_reopens_a_closed_call_and_the_reaper_ends_it(self):
        carrier = self.carrier()
        self.place()
        rec = self.intent()
        rec.expires = self.ago(NO_CALL_GRACE + 1)
        self.intents._cron_watch_calls()
        self.assertEqual(rec.state, 'completed')
        self.assertEqual(self.fetch(carrier.fetches()[0]), xml())
        self.assertEqual((rec.state, rec.sid, rec.ending, rec.ended_at),
                         ('cancel_pending', carrier.last_sid, False, False))
        self.intents._cron_reap_calls()
        self.assertEqual(len(carrier.sent('DELETE')), 1)
        self.assertEqual((rec.state, rec.ending), ('completed', 'gone'))

    def test_a_call_the_carrier_never_confirms_is_closed_and_frees_the_person(self):
        carrier = self.dialing('delete_not_propagating')
        self.past_watchdog()
        with self.assertLogs('odoo.addons.connect_apidaze.models.intent', 'WARNING'):
            self.intents._cron_watch_calls()
        rec = self.intent()
        self.assertEqual((rec.state, rec.ending), ('completed', 'unconfirmed'))
        self.assertEqual(self.words()[-1], ('failed', 'unconfirmed'))
        self.key = 'n' * 43
        self.place()
        self.assertEqual(len(carrier.sent('POST')), 2)
        deletes = len(carrier.sent('DELETE'))
        self.intents._cron_reap_calls()
        self.assertEqual(len(carrier.sent('DELETE')), deletes)

    def test_the_watchdog_waits_past_the_deadline(self):
        self.dialing('delete_not_propagating')
        self.past_deadline()
        self.intents._cron_watch_calls()
        self.assertEqual(self.intent().state, 'dialing')

    # Calling off, credentials gone
    def test_they_run_with_calling_turned_off(self):
        carrier = self.dialing()
        self.config.write({'dial_enabled': False, 'enabled': False})
        with patch.object(type(self.config), '_dialing_on', side_effect=AssertionError('asked')):
            self.past_deadline()
            self.intents._cron_reap_calls()
        self.assertEqual(len(carrier.sent('DELETE')), 1)
        self.assertEqual(self.intent().state, 'completed')

    def test_the_poller_runs_with_calling_turned_off(self):
        carrier = self.dialing()
        self.config.write({'dial_enabled': False})
        carrier.calls.clear()
        with patch.object(type(self.config), '_dialing_on', side_effect=AssertionError('asked')):
            self.intents._cron_poll_calls()
        self.assertEqual(self.intent().state, 'completed')

    def test_nothing_is_read_or_asked_without_credentials(self):
        carrier = self.dialing()
        self.forget_credentials()
        self.past_deadline()
        before = self.carrier_requests(carrier)
        with patch.object(type(self.config), '_credentials', side_effect=AssertionError('read')):
            self.intents._cron_poll_calls()
            self.intents._cron_reap_calls()
        self.assertEqual(self.carrier_requests(carrier), before)
        self.assertEqual(self.intent().state, 'dialing')

    def test_the_watchdog_still_closes_without_credentials(self):
        carrier = self.dialing()
        self.forget_credentials()
        self.past_watchdog()
        before = self.carrier_requests(carrier)
        with patch.object(type(self.config), '_credentials', side_effect=AssertionError('read')):
            self.intents._cron_watch_calls()
        self.assertEqual(self.carrier_requests(carrier), before)
        self.assertEqual((self.intent().state, self.intent().ending), ('completed', 'unconfirmed'))

    def test_they_read_credentials_only_for_the_calls_they_act_on(self):
        with patch.object(type(self.config), '_credentials', side_effect=AssertionError('read')), \
                self.assertNoLogs('odoo.addons.connect_apidaze.models.intent', 'WARNING'):
            for method in CRONS.values():
                getattr(self.intents, method)()

    # Scope and isolation
    def test_one_bad_call_does_not_stop_the_others(self):
        carrier = self.dialing()
        first = self.intent()
        self.past_deadline()
        first_sid = carrier.last_sid
        other = self.env['connect.apidaze.intent'].sudo().browse(first.id).copy({
            'key': 'o' * 43, 'nonce_hash': 'f' * 64, 'sid': 'not-a-uuid', 'state': 'dialing'})
        real = type(self.intents)._cleanup_row
        seen = []

        def flaky(model, find):
            seen.append(True)
            if len(seen) == 1:
                raise ProviderError('unknown')
            return real(model, find)
        with patch.object(type(self.intents), '_cleanup_row', flaky):
            self.intents._cron_reap_calls()
        self.assertEqual(len(seen), 2)
        self.assertTrue(other.exists())
        self.assertEqual(self.intent().sid, first_sid)

    def test_a_run_stops_working_when_its_time_is_up_and_commits_what_it_did(self):
        ran = []
        with patch('odoo.addons.connect_apidaze.models.intent.time.monotonic', side_effect=[0, 1, 60, 61]):
            self.intents._each([1, 2, 3], ran.append)
        self.assertEqual(ran, [1])

    def test_a_run_looks_at_a_bounded_number_of_calls(self):
        carrier = self.dialing()
        first = self.intent()
        self.past_deadline()
        with patch('odoo.addons.connect_apidaze.models.intent.CRON_BATCH', 1):
            self.assertEqual(self.intents._due([('state', '=', 'dialing')]), [first.id])
        self.assertTrue(carrier.calls)

    # Copies
    def neutralize(self):
        with file_open('connect_apidaze/data/neutralize.sql') as sql:
            self.env.flush_all()
            self.env.cr.execute(sql.read())
        self.env.invalidate_all()

    def test_neutralize_stops_the_crons(self):
        self.neutralize()
        for name in CRONS:
            self.assertFalse(self.env.ref('connect_apidaze.' + name).sudo().active)

    def test_nothing_runs_on_a_copy_even_if_a_cron_is_started(self):
        carrier = self.dialing()
        self.past_watchdog()
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', 'true')
        before = self.carrier_requests(carrier)
        for method in CRONS.values():
            getattr(self.intents, method)()
        self.assertEqual(self.carrier_requests(carrier), before)
        self.assertEqual(self.intent().state, 'dialing')
