# -*- coding: utf-8 -*-
"""Observability assertions for the workflow + priority subsystem.

Captures the structured log events produced by:
  - rule evaluation
  - priority recompute
  - aging cron tick
  - simulation
  - interflow move
"""

import logging
from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase3Observability(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({'name': 'P3 Obs Q'})
        cls.workflow = cls.env['connect.workflow'].create({
            'name': 'P3 Obs WF',
            'aging_enabled': True,
            'aging_period_seconds': 60,
            'aging_step': 1,
            'aging_max_boost': 100,
        })
        cls.queue.write({'workflow_id': cls.workflow.id})

    def test_priority_recompute_logged(self):
        # Priority_recompute is INFO only when priority changed; add
        # an always-fire boost rule so the recompute moves the priority.
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'Boost +10',
            'condition_domain': '[]',
            'priority_boost': 10,
        })
        with self.assertLogs(
                'odoo.addons.connect_enqueue.models.workflow',
                level=logging.INFO) as captured:
            t = self.env['connect.task'].create({
                'queue_id': self.queue.id, 'caller_sid': 'CSobs1',
            })
            self.workflow.apply_workflow_to_task(t)
        joined = '\n'.join(captured.output)
        self.assertIn('event=priority_recompute', joined)

    def test_aging_tick_logged(self):
        # Create an old pending task so aging produces a measurable boost.
        t = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CSobsage',
            'entered_at': fields.Datetime.now() - timedelta(seconds=300),
        })
        with self.assertLogs(
                'odoo.addons.connect_enqueue.models.workflow',
                level=logging.INFO) as captured:
            self.workflow._cron_recompute_effective_priority()
        joined = '\n'.join(captured.output)
        self.assertIn('event=aging_tick', joined)

    def test_simulation_logged(self):
        t = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CSobsim',
        })
        with self.assertLogs(
                'odoo.addons.connect_enqueue.models.workflow',
                level=logging.INFO) as captured:
            self.workflow.simulate(t.id)
        joined = '\n'.join(captured.output)
        self.assertIn('event=simulation', joined)

    def test_interflow_logged(self):
        target = self.env['connect.queue'].create({'name': 'P3 Esc'})
        target_wf = self.env['connect.workflow'].create({
            'name': 'P3 Esc WF', 'aging_enabled': False,
        })
        target.write({'workflow_id': target_wf.id})
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'Always Move',
            'condition_domain': '[]',
            'move_to_queue_id': target.id,
        })
        with self.assertLogs(
                'odoo.addons.connect_enqueue.models.workflow',
                level=logging.INFO) as captured:
            self.env['connect.task'].create({
                'queue_id': self.queue.id, 'caller_sid': 'CSint',
            })
        joined = '\n'.join(captured.output)
        self.assertIn('event=interflow_move', joined)
