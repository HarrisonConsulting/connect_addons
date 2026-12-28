# -*- coding: utf-8 -*-
"""Health-check unit tests for connect.dispatcher.health."""

from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase2Health(TransactionCase):

    def test_health_snapshot_returns_dict(self):
        Health = self.env['connect.dispatcher.health']
        snap = Health.get_health_snapshot()
        self.assertIsInstance(snap, dict)
        self.assertIn('failures', snap)
        self.assertIn('warnings', snap)
        self.assertIn('checked_at', snap)

    def _warnings_with_lastcall(self, xmlid, lastcall):
        self.env.ref(xmlid).sudo().lastcall = lastcall
        snapshot = self.env['connect.dispatcher.health']._cron_dispatch_health_check()
        return [w['check_name'] for w in snapshot['warnings']]

    def test_stale_cron_run_is_a_health_warning(self):
        xmlid = 'connect.ir_cron_reconcile_offered_reservations'
        check = 'reservation_reconciler_stale'
        now = fields.Datetime.now()
        self.assertIn(check, self._warnings_with_lastcall(xmlid, now - timedelta(hours=1)))
        self.assertNotIn(check, self._warnings_with_lastcall(xmlid, now))
        self.assertNotIn(check, self._warnings_with_lastcall(xmlid, False))

    def test_cron_in_a_failing_streak_is_a_health_warning(self):
        xmlid = 'connect.ir_cron_reconcile_offered_reservations'
        now = fields.Datetime.now()
        self.env.ref(xmlid).sudo().write(
            {'failure_count': 3, 'first_failure_date': now - timedelta(hours=1)})
        self.assertIn('reservation_reconciler_stale', self._warnings_with_lastcall(xmlid, now))

    def test_metrics_cron_writes_row(self):
        Metric = self.env['connect.dispatcher.metric']
        before = Metric.search_count([])
        self.env['connect.dispatcher.health']._cron_dispatch_metrics()
        after = Metric.search_count([])
        self.assertGreaterEqual(after, before + 1)
