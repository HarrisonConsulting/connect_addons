# -*- coding: utf-8 -*-
"""Observability event-type tests for the supervisor and EWT subsystems.

Asserts that structured event= keys appear at the expected log levels.
Uses self.assertLogs with a logger filter; events are sanitized via
log_utils.sanitize_payload at every controller-boundary site.
"""

import logging

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase4Observability(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({'name': 'P4 Obs Q'})

    def test_ewt_cron_emits_aggregate_info(self):
        with self.assertLogs(
                'odoo.addons.connect_enqueue.models.queue_ewt',
                level=logging.INFO) as cm:
            self.env['connect.queue'].sudo()._cron_compute_queue_ewt()
        joined = '\n'.join(cm.output)
        self.assertIn('event=ewt_cron_tick', joined)

    def test_sl_cron_emits_aggregate_info(self):
        with self.assertLogs(
                'odoo.addons.connect_enqueue.models.sl_alert',
                level=logging.INFO) as cm:
            self.env['connect.sl.alert']._cron_check_sl_alerts()
        joined = '\n'.join(cm.output)
        self.assertIn('event=sl_cron_tick', joined)

    def test_health_check_runs_phase4_invariants(self):
        # Run health check; verify it does not raise even when queue
        # primitives are quiescent.
        snapshot = self.env[
            'connect.dispatcher.health']._cron_dispatch_health_check()
        # Snapshot dict is the contract.
        self.assertIn('checked_at', snapshot)
        self.assertIn('failures', snapshot)
        self.assertIn('warnings', snapshot)
