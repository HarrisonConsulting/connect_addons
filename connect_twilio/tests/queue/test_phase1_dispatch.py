# -*- coding: utf-8 -*-
"""Dispatch integration tests — dispatch reads agent activity.

The dual-write to connect.user.presence_status / dnd_enabled was retired.
_get_available_agents now reads agent.activity_id directly; the legacy field
names remain as compute readers for external callers.
"""

from odoo.tests import new_test_user, TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase1Dispatch(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Dispatch Domain',
            'subdomain': 'dispatch',
        })
        cls.user = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + 'dispatcher').id,
            'username': 'dispatcher',
            'domain': cls.domain.id,
            'sip_enabled': False,
            'client_enabled': True,
        })
        cls.agent = cls.env['connect.agent'].create({
            'connect_user_id': cls.user.id,
        })
        cls.queue = cls.env['connect.queue'].create({
            'name': 'Dispatch Q',
            'skip_unavailable': True,
        })
        # Legacy `agents` M2M removed; populate via connect.agent.queue.
        cls.env['connect.agent.queue'].create({
            'agent_id': cls.agent.id,
            'queue_id': cls.queue.id,
        })

    def test_dispatch_excludes_agent_in_lunch(self):
        self.agent.set_activity(
            self.env.ref('connect.activity_lunch').id)
        self.user.invalidate_recordset()
        self.assertNotIn(self.user, self.queue._get_available_agents())

    def test_dispatch_includes_agent_in_ready(self):
        self.agent.set_activity(
            self.env.ref('connect.activity_ready').id)
        self.user.invalidate_recordset()
        self.assertIn(self.user, self.queue._get_available_agents())

    def test_dispatch_excludes_talking_agent(self):
        self.agent.set_activity(
            self.env.ref('connect.activity_talking').id)
        self.user.invalidate_recordset()
        self.assertNotIn(self.user, self.queue._get_available_agents())

    def test_legacy_field_projection_after_transition(self):
        """presence_status / dnd_enabled are computes derived from
        agent.activity_id. After a Ready transition, the compute resolves
        to ('available', False) and the dispatcher filter is consistent."""
        self.agent.set_activity(
            self.env.ref('connect.activity_ready').id)
        self.user.invalidate_recordset()
        self.assertIn(self.user, self.queue._get_available_agents())
        self.user.invalidate_recordset()
        self.assertEqual(self.user.presence_status, 'available')
        self.assertFalse(self.user.dnd_enabled)
