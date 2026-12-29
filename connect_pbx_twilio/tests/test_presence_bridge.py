# -*- coding: utf-8 -*-
"""Presence bridge compute tests.

Verifies that presence_status and dnd_enabled on connect.user correctly
derive from the linked agent's current activity.
"""

from odoo.tests import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestPresenceBridge(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Presence Bridge Domain',
            'subdomain': 'presencebridge',
        })
        cls.user = cls.env['connect.user'].with_context(no_twilio_create=True).create({
            'user': new_test_user(cls.env, login='presence-bridge').id, 'username': 'pbuser', 'domain': cls.domain.id,
            'sip_enabled': False, 'client_enabled': True,
        })
        cls.agent = cls.env['connect.agent'].create({
            'connect_user_id': cls.user.id,
        })
        cls.ready = cls.env.ref('connect.activity_ready')
        cls.lunch = cls.env.ref('connect.activity_lunch')

    def test_presence_status_derives_from_activity(self):
        """Ready activity maps to presence_status='available'."""
        self.agent.set_activity(self.ready.id)
        self.user.invalidate_recordset()
        self.assertEqual(self.user.presence_status, 'available')

    def test_dnd_enabled_derives_from_activity(self):
        """Lunch (unavailable category) maps to dnd_enabled=True."""
        self.agent.set_activity(self.lunch.id)
        self.user.invalidate_recordset()
        self.assertTrue(self.user.dnd_enabled)

    def test_compute_stays_in_lockstep(self):
        """Both fields update consistently across multiple transitions."""
        self.agent.set_activity(self.ready.id)
        self.user.invalidate_recordset()
        self.assertEqual(self.user.presence_status, 'available')
        self.assertFalse(self.user.dnd_enabled)
        self.agent.set_activity(self.lunch.id)
        self.user.invalidate_recordset()
        self.assertTrue(self.user.dnd_enabled)

    def test_update_presence_does_not_overwrite_computed_status(self):
        """Softphone presence RPCs must not write the computed presence_status."""
        self.user.user = self.env.user
        self.agent.set_activity(self.ready.id)
        self.user.invalidate_recordset()
        self.env['connect.user'].update_presence('on_call')
        self.user.invalidate_recordset()
        self.assertEqual(self.user.presence_status, 'available')
        self.assertTrue(self.user.presence_updated)
