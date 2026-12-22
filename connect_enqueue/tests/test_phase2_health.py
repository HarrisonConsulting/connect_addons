# -*- coding: utf-8 -*-
"""Health-check unit tests for connect.dispatcher.health."""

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

    def test_health_run_records_heartbeat(self):
        self.env['connect.dispatcher.health']._cron_dispatch_health_check()
        last = self.env['ir.config_parameter'].sudo().get_param(
            'connect_enqueue.health_check_last_run')
        self.assertTrue(last)

    def test_metrics_cron_writes_row(self):
        Metric = self.env['connect.dispatcher.metric']
        before = Metric.search_count([])
        self.env['connect.dispatcher.health']._cron_dispatch_metrics()
        after = Metric.search_count([])
        self.assertGreaterEqual(after, before + 1)
