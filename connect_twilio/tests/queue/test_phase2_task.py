# -*- coding: utf-8 -*-
"""connect.task tests.

Verifies the dispatcher fires from create, the entered_at trigger is
installed on the new table, skill / capacity filters work, and the
short_abandon compute is correct.
"""

from odoo.tests import new_test_user, TransactionCase, tagged
from odoo.exceptions import ValidationError

from odoo.addons.connect.tests.queue.common import set_capacity


@tagged('post_install', '-at_install')
class TestPhase2Task(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Phase2 Task Domain',
            'subdomain': 'phase2task',
        })
        cls.user = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + 'p2tuser').id,
            'username': 'p2tuser',
            'domain': cls.domain.id,
            'sip_enabled': False,
            'client_enabled': True,
        })
        cls.agent = cls.env['connect.agent'].create({
            'connect_user_id': cls.user.id,
        })
        set_capacity(cls.env, cls.agent, 'voice', 1)
        cls.queue = cls.env['connect.queue'].create({
            'name': 'Phase2 Task Q',
            'strategy': 'longest_idle',
            'skip_unavailable': True,
        })
        cls.env['connect.agent.queue'].create({
            'agent_id': cls.agent.id,
            'queue_id': cls.queue.id,
        })
        cls.ready = cls.env.ref('connect.activity_ready')

    def _make_ready(self):
        self.agent.set_activity(self.ready.id)

    def test_task_create_no_eligible_agent_remains_pending(self):
        # Agent in Offline; create task; should remain pending.
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSno_eligible',
        })
        self.assertEqual(task.state, 'pending')
        self.assertFalse(task.current_reservation_id)

    def test_capacity_zero_excludes_agent(self):
        cap = self.agent.channel_capacity_ids.filtered(
            lambda c: c.channel == 'voice')
        cap.write({'max_concurrent': 0})
        self._make_ready()
        Dispatcher = self.env['connect.dispatcher']
        self.assertFalse(Dispatcher._has_capacity(self.agent, 'voice'))

    def test_required_skill_filters_agents(self):
        skill = self.env['connect.skill'].create({
            'name': 'Spanish', 'code': 'spanish',
        })
        self._make_ready()
        # Task that requires the skill: agent without skill is filtered.
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSskill_filter',
            'required_skill_ids': [(0, 0, {
                'skill_id': skill.id,
                'level_min': '3',
            })],
        })
        # No reservation should exist — skill mismatch.
        self.assertEqual(task.state, 'pending')
        self.assertFalse(task.current_reservation_id)

    def test_entered_at_immutable_on_task(self):
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSimmutable',
        })
        original = task.entered_at
        new_value = original.replace(year=original.year + 1)
        with self.assertRaises(ValidationError):
            task.write({'entered_at': new_value})

    def test_short_abandon_flag(self):
        self.queue.write({'short_abandon_seconds': 5})
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSshortab',
        })
        from datetime import timedelta
        task.write({
            'state': 'abandoned',
            'abandoned_at': task.entered_at + timedelta(seconds=3),
        })
        self.assertTrue(task.short_abandon)

    def test_bridge_task_marks_bridge(self):
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSbridge',
            'is_bridge': True,
        })
        self.assertTrue(task.is_bridge)
