"""A call the history keeps refusing is retried a bounded number of times, and cannot starve the calls behind it."""
from contextlib import contextmanager
from unittest.mock import patch

from odoo.tests import tagged

from ..models import inbound as inbound_module
from ..models import intent as intent_module
from ..models import ledger_retry
from .test_inbound import InboundCase


@tagged('post_install', '-at_install')
class TestLedgerRetry(InboundCase):
    @contextmanager
    def refused(self):
        """Core refuses every write to the history: the call is marked waiting and nothing is written."""
        def park(rec):
            rec.ledger_waiting = True
        with patch.object(type(self.rows), '_emit', park), patch.object(type(self.intents), '_emit', park):
            yield

    def waiting(self, count=1):
        """Closed incoming calls the history refused: ledger_waiting, nothing written."""
        carrier = self.carrier()
        sids = []
        with self.refused():
            for _ in range(count):
                sid, _script = self.incoming(carrier)
                del carrier.calls[sid]
                sids.append(sid)
            self.intents._cron_poll_calls()
            self.rows._cron_look()
        rows = [self.row(sid) for sid in sids]
        for row in rows:
            self.assertEqual((row.state, row.ledger_done, row.ledger_waiting), ('closed', False, True))
        return rows

    @contextmanager
    def batch(self, size):
        """Each cron looks at SIZE rows in a run."""
        with patch.object(intent_module, 'CRON_BATCH', size), patch.object(inbound_module, 'CRON_BATCH', size):
            yield

    @contextmanager
    def failing(self, bad):
        """Writing the rows BAD to the history raises, as a refusal by core does, and says so; any other is written."""
        original = type(self.rows)._emit

        def emit(rec):
            if rec.id in bad.ids:
                raise ValueError('refused')
            return original(rec)
        with self.assertLogs(inbound_module.__name__, 'WARNING'), patch.object(type(self.rows), '_emit', emit):
            yield

    def test_a_failing_row_waits_longer_each_time_and_is_given_up(self):
        row, = self.waiting()
        with self.failing(row):
            self.intents._cron_replay_ledger()
            self.assertEqual(row.ledger_attempts, 1)
            self.assertTrue(row.ledger_retry_at)
            # Within its wait the row is left alone, whichever cron comes by.
            self.intents._cron_replay_ledger()
            self.assertEqual(row.ledger_attempts, 1)
            waits = []
            while not row.ledger_stuck:
                row.ledger_retry_at = self.ago(1)
                self.intents._cron_replay_ledger()
                waits.append(row.ledger_retry_at - self.ago(0))
                self.assertGreater(row.ledger_attempts, 1)
                self.assertLess(row.ledger_attempts, ledger_retry.LEDGER_ATTEMPTS + 1)
        self.assertEqual(row.ledger_attempts, ledger_retry.LEDGER_ATTEMPTS)
        self.assertEqual(waits, sorted(waits))
        self.assertTrue(row.ledger_waiting and not row.ledger_done)
        # A row given up is left alone even when its wait is over.
        row.ledger_retry_at = self.ago(1)
        self.intents._cron_replay_ledger()
        self.assertEqual(row.ledger_attempts, ledger_retry.LEDGER_ATTEMPTS)

    def test_a_row_that_keeps_failing_cannot_starve_the_rows_behind_it(self):
        bad, good = self.waiting(2)
        with self.batch(1), self.failing(bad):
            self.intents._cron_replay_ledger()
            self.assertEqual((bad.ledger_attempts, good.ledger_done), (1, False))
            self.intents._cron_replay_ledger()
        self.assertEqual((bad.ledger_attempts, good.ledger_done), (1, True))

    def test_a_row_the_poller_cannot_write_is_handed_to_the_replay_and_starves_nothing(self):
        carrier = self.carrier()
        bad_sid, _script = self.incoming(carrier)
        good_sid, _script = self.incoming(carrier)
        del carrier.calls[bad_sid], carrier.calls[good_sid]
        bad, good = self.row(bad_sid), self.row(good_sid)
        with self.failing(bad):
            self.intents._cron_poll_calls()
        self.assertEqual((bad.state, good.state, good.ledger_done), ('closed', 'closed', True))
        self.assertEqual((bad.ledger_attempts, bad.ledger_waiting), (1, True))
        bad.ledger_retry_at = False
        with self.batch(1):
            self.rows._cron_look()
        self.assertEqual((bad.ledger_attempts, bad.ledger_done), (1, False))
        self.intents._cron_replay_ledger()
        self.assertTrue(bad.ledger_done)

    def test_a_call_given_up_and_written_again_on_request_is_written_however_old(self):
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        del carrier.calls[sid]
        row = self.row(sid)
        with self.failing(row):
            self.intents._cron_poll_calls()
            for _ in range(ledger_retry.LEDGER_ATTEMPTS - 1):
                row.ledger_retry_at = self.ago(1)
                self.intents._cron_replay_ledger()
        self.assertEqual((row.state, row.ledger_stuck, row.ledger_done), ('closed', True, False))
        row.ended_at = self.ago(3 * 24 * 3600)
        self.config.action_retry_ledger()
        self.intents._cron_replay_ledger()
        self.assertTrue(row.ledger_done)

    def test_the_poller_leaves_a_waiting_row_to_the_replay(self):
        row, = self.waiting()
        self.rows._cron_look()
        self.assertFalse(row.ledger_done)
        self.intents._cron_replay_ledger()
        self.assertTrue(row.ledger_done)

    def test_a_placed_call_is_given_up_the_same_way(self):
        placed = self.dialing()
        placed.calls.clear()
        rec = self.intent()
        rec.answered_at = self.ago(75)
        with self.refused():
            self.intents._cron_poll_calls()
        self.assertTrue(rec.ledger_waiting)
        with self.assertLogs(intent_module.__name__, 'WARNING'), \
                patch.object(type(self.intents), '_emit', side_effect=ValueError('refused')):
            for _ in range(ledger_retry.LEDGER_ATTEMPTS):
                rec.ledger_retry_at = self.ago(1)
                self.intents._cron_replay_ledger()
        self.assertEqual((rec.ledger_attempts, rec.ledger_stuck, rec.ledger_done),
                         (ledger_retry.LEDGER_ATTEMPTS, True, False))

    def test_a_copy_replays_nothing(self):
        row, = self.waiting()
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', 'True')
        self.intents._cron_replay_ledger()
        self.assertFalse(row.ledger_done)
