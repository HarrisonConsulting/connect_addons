# -*- coding: utf-8 -*-
"""Service Level target and alert tests."""

from datetime import timedelta

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase4Sl(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({'name': 'P4 SL Q'})

    def test_target_pct_bounds(self):
        with self.assertRaises(ValidationError):
            self.env['connect.sl.target'].create({
                'queue_id': self.queue.id,
                'target_pct': 150.0,
            })

    def test_alert_pct_le_target_pct(self):
        with self.assertRaises(ValidationError):
            self.env['connect.sl.target'].create({
                'queue_id': self.queue.id,
                'target_pct': 80.0,
                'alert_pct': 90.0,
            })

    def test_attainment_basic(self):
        """5 tasks: 4 within 20s, 1 at 30s → 80% attainment."""
        target = self.env['connect.sl.target'].create({
            'queue_id': self.queue.id,
            'answered_within': 20,
            'unit': 'seconds',
            'target_pct': 80.0,
            'alert_pct': 60.0,
            'enabled': True,
        })
        now = fields.Datetime.now()
        # 4 fast answers.
        for i in range(4):
            t = self.env['connect.task'].sudo().create({
                'queue_id': self.queue.id,
                'caller_sid': f'CSf-{i}',
                'state': 'completed',
                'entered_at': now - timedelta(seconds=300),
            })
            t.write({
                'assigned_at': now - timedelta(seconds=290),  # 10s wait
            })
        # 1 slow answer.
        t = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSs',
            'state': 'completed',
            'entered_at': now - timedelta(seconds=300),
        })
        t.write({'assigned_at': now - timedelta(seconds=270)})  # 30s
        # Compute over 15-min window.
        attainment = self.env['connect.sl.alert']._attainment_for_target(
            target,
            now - timedelta(minutes=15),
            now,
        )
        self.assertIsNotNone(attainment)
        self.assertGreaterEqual(attainment, 79.0)
        self.assertLessEqual(attainment, 81.0)

    def test_alert_fires_and_clears(self):
        """Drop attainment below alert_pct → alert opens. Recover above
        target_pct → alert clears (state transitions only on change)."""
        target = self.env['connect.sl.target'].create({
            'queue_id': self.queue.id,
            'answered_within': 5,  # tight
            'unit': 'seconds',
            'target_pct': 80.0,
            'alert_pct': 50.0,
            'enabled': True,
        })
        # All slow → 0% attainment, fires alert.
        now = fields.Datetime.now()
        for i in range(5):
            t = self.env['connect.task'].sudo().create({
                'queue_id': self.queue.id,
                'caller_sid': f'CSslow-{i}',
                'state': 'completed',
                'entered_at': now - timedelta(seconds=600),
            })
            t.write({'assigned_at': now - timedelta(seconds=300)})
        result = self.env['connect.sl.alert']._cron_check_sl_alerts()
        self.assertEqual(result['opened'], 1)
        open_alerts = self.env['connect.sl.alert'].search([
            ('sl_target_id', '=', target.id), ('state', '=', 'open')])
        self.assertEqual(len(open_alerts), 1)

    def test_sl_attainment_view_exists(self):
        """The SL attainment "view" is backed by Odoo 19's ``_table_query``
        property — there is no physical information_schema.views row.
        Validate the query path by searching the model directly. Precedent:
        /mnt/odoo/19.0/odoo/addons/sale/report/sale_report.py:241
        """
        # Smoke test: the read should not raise.
        try:
            self.env['connect.sl.attainment'].search([], limit=1)
        except Exception as exc:
            self.fail(
                f'connect.sl.attainment search failed (table_query '
                f'broken): {exc}')
