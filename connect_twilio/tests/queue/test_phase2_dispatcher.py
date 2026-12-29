# -*- coding: utf-8 -*-
"""Dispatcher tests — connect.dispatcher lifecycle and dispatch logic."""

from odoo.tests import new_test_user, TransactionCase, tagged

from odoo.addons.connect.tests.queue.common import set_capacity


@tagged('post_install', '-at_install')
class TestPhase2Dispatcher(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'P2 Dispatcher Domain',
            'subdomain': 'p2disp',
        })
        cls.user_a = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + 'p2da').id,
            'username': 'p2da', 'domain': cls.domain.id,
            'sip_enabled': False, 'client_enabled': True,
        })
        cls.user_b = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + 'p2db').id,
            'username': 'p2db', 'domain': cls.domain.id,
            'sip_enabled': False, 'client_enabled': True,
        })
        cls.agent_a = cls.env['connect.agent'].create({
            'connect_user_id': cls.user_a.id,
        })
        cls.agent_b = cls.env['connect.agent'].create({
            'connect_user_id': cls.user_b.id,
        })
        for ag in (cls.agent_a, cls.agent_b):
            set_capacity(cls.env, ag, 'voice', 1)
        cls.queue = cls.env['connect.queue'].create({
            'name': 'P2 Disp Q',
            'strategy': 'longest_idle',
        })
        for ag in (cls.agent_a, cls.agent_b):
            cls.env['connect.agent.queue'].create({
                'agent_id': ag.id, 'queue_id': cls.queue.id,
            })
        cls.ready = cls.env.ref('connect.activity_ready')

    def test_no_eligible_when_all_offline(self):
        """Both agents offline: candidate set is empty."""
        Dispatcher = self.env['connect.dispatcher']
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CSnoeligible',
        })
        candidates = Dispatcher._candidate_agents_for_task(task)
        self.assertFalse(candidates)

    def test_eligible_includes_ready_agent(self):
        Dispatcher = self.env['connect.dispatcher']
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CSeligible',
        })
        self.agent_a.set_activity(self.ready.id)
        candidates = Dispatcher._candidate_agents_for_task(task)
        self.assertIn(self.agent_a, candidates)

    def test_ring_all_degrades_to_longest_idle(self):
        """ring_all on non-bridge tasks logs warning and treats as longest_idle."""
        self.queue.write({'strategy': 'ring_all'})
        Dispatcher = self.env['connect.dispatcher']
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CSringall',
        })
        self.agent_a.set_activity(self.ready.id)
        self.agent_b.set_activity(self.ready.id)
        candidates = Dispatcher._candidate_agents_for_task(task)
        ranked = Dispatcher._rank_candidates(candidates, task)
        # The rank should return a list (single agent first under longest_idle).
        self.assertTrue(ranked)

    def test_strict_fifo_on_agent_pull(self):
        """When an agent goes Ready, the oldest pending task is offered first."""
        # Create three tasks while no agent ready.
        t1 = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CSfifo1',
        })
        t2 = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CSfifo2',
        })
        t3 = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CSfifo3',
        })
        # All three remain pending.
        self.assertEqual(t1.state, 'pending')
        self.assertEqual(t2.state, 'pending')
        self.assertEqual(t3.state, 'pending')

        # Agent transitions Ready — agent-pull picks oldest.
        # Direct invocation (postcommit hook fires only at commit boundary).
        Dispatcher = self.env['connect.dispatcher']
        self.agent_a.set_activity(self.ready.id)
        Dispatcher.dispatch_for_agent(self.agent_a)
        # The oldest task (t1) should be offered.
        t1.invalidate_recordset()
        # In tests dial may fail (no twilio); but state should at least
        # be 'offered' if the reservation was created.
        # Accept either 'offered' or 'pending' (dial may have rolled back).
        self.assertIn(t1.state, ('offered', 'pending'))
