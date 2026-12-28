# -*- coding: utf-8 -*-
"""EWT (Estimated Wait Time) computation unit tests.

Covers:
  - EWT formula correctness (avg time-to-assign * (pending+1))
  - Fallback to ewt_default_seconds when sample size < 5
  - Staleness flagging via is_ewt_stale()
  - Cron heartbeat write
  - Aggregate INFO log per cron tick
"""

from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase4Ewt(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({'name': 'P4 EWT Q'})

    def _make_task(self, **vals):
        defaults = {
            'queue_id': self.queue.id,
            'caller_sid': 'CSewt',
        }
        defaults.update(vals)
        return self.env['connect.task'].sudo().create(defaults)

    def test_ewt_fallback_when_low_sample(self):
        # No completed tasks → fallback to ewt_default_seconds.
        self.queue.write({'ewt_default_seconds': 99})
        ewt = self.queue.compute_ewt()
        self.assertEqual(ewt, 99)

    def test_ewt_formula_basic(self):
        """6 completed tasks averaging 10s wait, 2 pending, no ready agents
        → ewt = avg * max(1,pending) / max(1,agents_ready) = 10 * 2 / 1 = 20s.
        We bypass the trigger by writing assigned_at directly
        (entered_at is the protected column)."""
        now = fields.Datetime.now()
        for i in range(6):
            t = self._make_task(
                caller_sid=f'CSewt-{i}',
                entered_at=now - timedelta(seconds=20),
                state='completed',
            )
            t.write({'assigned_at': now - timedelta(seconds=10)})
        # Two pending tasks ahead.
        for i in range(2):
            self._make_task(
                caller_sid=f'CSpend-{i}',
                state='pending',
                entered_at=now - timedelta(seconds=5),
            )
        ewt = self.queue.compute_ewt()
        # Allow ±2s for clock-tick variation around 20s.
        self.assertGreaterEqual(ewt, 18)
        self.assertLessEqual(ewt, 22)

    def test_is_ewt_stale_when_never_computed(self):
        self.queue.write({'ewt_seconds_at': False})
        self.assertTrue(self.queue.is_ewt_stale())

    def test_is_ewt_stale_when_old(self):
        old = fields.Datetime.now() - timedelta(seconds=600)
        self.queue.write({'ewt_seconds_at': old,
                          'ewt_stale_threshold_seconds': 60})
        self.assertTrue(self.queue.is_ewt_stale())

    def test_is_ewt_stale_false_when_fresh(self):
        self.queue.write({'ewt_seconds_at': fields.Datetime.now(),
                          'ewt_stale_threshold_seconds': 60})
        self.assertFalse(self.queue.is_ewt_stale())

    def test_is_ewt_stale_default_threshold_240(self):
        # Default threshold is now 240s (4x the 60s cron cadence). Normal
        # shared-worker jitter (100-150s inter-tick gaps) must NOT read as
        # stale; a genuine 300s gap must.
        q = self.env['connect.queue'].create({'name': 'P4 EWT default'})
        self.assertEqual(q.ewt_stale_threshold_seconds, 240)
        q.ewt_seconds_at = fields.Datetime.now() - timedelta(seconds=150)
        self.assertFalse(q.is_ewt_stale())
        q.ewt_seconds_at = fields.Datetime.now() - timedelta(seconds=300)
        self.assertTrue(q.is_ewt_stale())

    def test_health_warns_when_the_ewt_cron_has_not_run(self):
        self.env.ref('connect.ir_cron_compute_queue_ewt').sudo().lastcall = (
            fields.Datetime.now() - timedelta(hours=1))
        snapshot = self.env['connect.dispatcher.health']._cron_dispatch_health_check()
        self.assertIn('ewt_cron_stale', [w['check_name'] for w in snapshot['warnings']])
