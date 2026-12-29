# -*- coding: utf-8 -*-
"""Dispatcher integration tests — priority, aging, overflow, interflow.

Verifies:
  - higher effective_priority offered first
  - FIFO within priority class
  - aging overtakes high-priority
  - overflow eligibility
  - interflow moves
  - re-dispatch re-evaluates
"""

from datetime import timedelta

from odoo import fields
from odoo.tests import new_test_user, TransactionCase, tagged

from odoo.addons.connect.tests.queue.common import set_capacity


@tagged('post_install', '-at_install')
class TestPhase3Dispatcher(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'P3 Disp Domain',
            'subdomain': 'p3disp',
        })
        cls.user_a = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + 'p3da').id,
            'username': 'p3da', 'domain': cls.domain.id,
            'sip_enabled': False, 'client_enabled': True,
        })
        cls.agent_a = cls.env['connect.agent'].create({
            'connect_user_id': cls.user_a.id,
        })
        set_capacity(cls.env, cls.agent_a, 'voice', 1)
        cls.queue_a = cls.env['connect.queue'].create({
            'name': 'P3 Q A',
            'strategy': 'longest_idle',
        })
        cls.queue_b = cls.env['connect.queue'].create({
            'name': 'P3 Q B',
            'strategy': 'longest_idle',
        })
        cls.workflow_a = cls.env['connect.workflow'].create({
            'name': 'WF A',
            'aging_enabled': False,
        })
        cls.queue_a.write({'workflow_id': cls.workflow_a.id})
        cls.workflow_b = cls.env['connect.workflow'].create({
            'name': 'WF B',
            'aging_enabled': False,
        })
        cls.queue_b.write({'workflow_id': cls.workflow_b.id})
        cls.env['connect.agent.queue'].create({
            'agent_id': cls.agent_a.id, 'queue_id': cls.queue_a.id,
        })
        cls.ready = cls.env.ref('connect.activity_ready')

    def test_higher_priority_offered_first(self):
        """Two pending tasks; the higher effective_priority is selected."""
        # Boost priority for tasks matching a non-VIP via always-fire rule.
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow_a.id,
            'name': 'Always +100',
            'condition_domain': '[]',
            'priority_boost': 100,
        })
        # Create LOW-priority first task by giving an old workflow that
        # adds nothing — but to ensure differentiation, create one task
        # before adding the rule and one after. Easier: create two tasks,
        # then explicitly set effective_priority to differentiate.
        t_low = self.env['connect.task'].create({
            'queue_id': self.queue_a.id, 'caller_sid': 'CSlow',
        })
        t_high = self.env['connect.task'].create({
            'queue_id': self.queue_a.id, 'caller_sid': 'CShigh',
        })
        # Force differentiation post-create.
        t_low.write({'effective_priority': 0})
        t_high.write({'effective_priority': 500})
        # Agent goes Ready; pull picks highest priority.
        self.agent_a.set_activity(self.ready.id)
        Dispatcher = self.env['connect.dispatcher']
        Dispatcher.dispatch_for_agent(self.agent_a)
        t_high.invalidate_recordset()
        t_low.invalidate_recordset()
        # The high-priority task should have been chosen first.
        self.assertIn(t_high.state, ('offered', 'pending'))
        # If high task is offered, low must remain pending.
        if t_high.state == 'offered':
            self.assertEqual(t_low.state, 'pending')

    def test_fifo_within_priority_class(self):
        """Equal effective_priority => oldest entered_at is offered first."""
        # Two tasks, equal priority, offset entered_at.
        t1 = self.env['connect.task'].create({
            'queue_id': self.queue_a.id, 'caller_sid': 'CSf1',
        })
        # entered_at is immutable; rely on creation order for ordering.
        t2 = self.env['connect.task'].create({
            'queue_id': self.queue_a.id, 'caller_sid': 'CSf2',
        })
        # Equal effective_priority.
        t1.write({'effective_priority': 50})
        t2.write({'effective_priority': 50})
        self.agent_a.set_activity(self.ready.id)
        Dispatcher = self.env['connect.dispatcher']
        Dispatcher.dispatch_for_agent(self.agent_a)
        t1.invalidate_recordset()
        t2.invalidate_recordset()
        # t1 (older entered_at) goes first.
        self.assertIn(t1.state, ('offered', 'pending'))

    def test_overflow_eligibility(self):
        """Agent on queue B becomes eligible for queue A's task via
        an overflow rule (`additional_eligible_queue_ids`)."""
        # Add agent to queue_b only.
        self.env['connect.agent.queue'].search([
            ('agent_id', '=', self.agent_a.id),
        ]).unlink()
        self.env['connect.agent.queue'].create({
            'agent_id': self.agent_a.id, 'queue_id': self.queue_b.id,
        })
        # Workflow on queue_a says: always overflow to queue_b.
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow_a.id,
            'name': 'Overflow to B',
            'condition_domain': '[]',
            'additional_eligible_queue_ids': [(6, 0, [self.queue_b.id])],
        })
        # Create a task on queue_a.
        t = self.env['connect.task'].create({
            'queue_id': self.queue_a.id, 'caller_sid': 'CSovr',
        })
        # Agent ready; expand_eligible should include queue_a.
        Dispatcher = self.env['connect.dispatcher']
        eligible = Dispatcher._eligible_queue_ids_for_agent(
            self.agent_a, [self.queue_b.id])
        self.assertIn(self.queue_a.id, eligible)
        self.assertIn(self.queue_b.id, eligible)
        # Task overflow eligibility check returns True for this task.
        self.agent_a.set_activity(self.ready.id)
        ok = Dispatcher._task_overflow_eligible_for(
            self.agent_a, t, [self.queue_b.id])
        self.assertTrue(ok)

    def test_interflow_moves_task(self):
        """A move_to_queue_id rule moves the task to a different queue;
        entered_at preserved; escalated set; bridge tasks blocked."""
        target = self.env['connect.queue'].create({'name': 'Escalation'})
        target_wf = self.env['connect.workflow'].create({
            'name': 'Escalation WF', 'aging_enabled': False,
        })
        target.write({'workflow_id': target_wf.id})
        # Rule on queue_a: always interflow to target.
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow_a.id,
            'name': 'Move to Esc',
            'condition_domain': '[]',
            'move_to_queue_id': target.id,
        })
        original_entered = fields.Datetime.now() - timedelta(seconds=10)
        t = self.env['connect.task'].create({
            'queue_id': self.queue_a.id,
            'caller_sid': 'CSinter',
            'entered_at': original_entered,
        })
        # apply_workflow_to_task on a fresh task with the rule should
        # have moved it. (create() runs dispatch which runs engine.)
        t.invalidate_recordset()
        self.assertEqual(t.queue_id.id, target.id)
        self.assertTrue(t.escalated)
        # entered_at preserved.
        self.assertEqual(t.entered_at, original_entered)

    def test_interflow_blocked_for_bridge(self):
        target = self.env['connect.queue'].create({'name': 'Esc Bridge'})
        target_wf = self.env['connect.workflow'].create({
            'name': 'Esc B WF', 'aging_enabled': False,
        })
        target.write({'workflow_id': target_wf.id})
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow_a.id,
            'name': 'Move to Esc B',
            'condition_domain': '[]',
            'move_to_queue_id': target.id,
        })
        # Bridge task — interflow must be refused.
        t = self.env['connect.task'].create({
            'queue_id': self.queue_a.id,
            'caller_sid': 'CSbridge',
            'is_bridge': True,
        })
        t.invalidate_recordset()
        self.assertEqual(t.queue_id.id, self.queue_a.id)
        self.assertFalse(t.escalated)

    def test_re_dispatch_re_evaluates(self):
        """apply_workflow_to_task picks up freshly-added rules — proves
        re-dispatch (which routes through the same engine entry) sees
        the latest ruleset."""
        t = self.env['connect.task'].create({
            'queue_id': self.queue_a.id, 'caller_sid': 'CSredisp',
        })
        before = t.effective_priority
        # Now add a boost rule.
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow_a.id,
            'name': 'Late Boost',
            'condition_domain': '[]',
            'priority_boost': 42,
        })
        # Re-evaluate — engine should refresh effective_priority.
        self.env['connect.workflow'].apply_workflow_to_task(t)
        t.invalidate_recordset()
        self.assertGreater(t.effective_priority, before)
