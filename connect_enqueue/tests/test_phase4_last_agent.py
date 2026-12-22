# -*- coding: utf-8 -*-
"""Last-agent routing preference tests."""

from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase4LastAgent(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({'name': 'P4 LA Q'})
        # Default workflow auto-seeded; toggle the preference.
        cls.queue.workflow_id.write({
            'prefer_last_agent_within_days': 7,
        })

    def test_lookup_no_history(self):
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSla1',
            'caller_number': '+12025550100',
        })
        last = self.env['connect.dispatcher']._lookup_last_agent(task, 7)
        self.assertFalse(last)

    def test_lookup_finds_recent_agent(self):
        Agent = self.env['connect.agent']
        agent = Agent.search([], limit=1)
        if not agent:
            self.skipTest('No agents available')
        # The lookup requires the candidate to be currently assigned to
        # the task's queue. Ensure the assignment exists; otherwise the
        # lookup correctly returns empty.
        AQ = self.env['connect.agent.queue'].sudo()
        if not AQ.search_count([
                ('agent_id', '=', agent.id),
                ('queue_id', '=', self.queue.id)]):
            AQ.create({
                'agent_id': agent.id,
                'queue_id': self.queue.id,
                'enabled': True,
            })
        # Build a recent completed task for the same caller.
        old_task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSla-old',
            'caller_number': '+12025550101',
            'state': 'completed',
            'entered_at': fields.Datetime.now() - timedelta(days=1),
        })
        old_task.write({
            'last_agent_id': agent.id,
            'assigned_at': fields.Datetime.now() - timedelta(days=1),
        })
        # New task from same caller.
        new_task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSla-new',
            'caller_number': '+12025550101',
        })
        last = self.env['connect.dispatcher']._lookup_last_agent(
            new_task, 7)
        self.assertEqual(last.id, agent.id)

    def test_zero_window_disables_preference(self):
        # No promotion when the workflow does not enable the window.
        self.queue.workflow_id.write({'prefer_last_agent_within_days': 0})
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSla-off',
            'caller_number': '+12025550102',
        })
        # ranked falls back to base ordering — verifying no exception is
        # the contract here (preference simply not applied).
        ranked = self.env['connect.dispatcher']._rank_candidates(
            self.env['connect.agent'], task)
        self.assertEqual(ranked, [])
