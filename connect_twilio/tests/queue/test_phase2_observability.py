# -*- coding: utf-8 -*-
"""Observability test discipline.

Asserts on log capture using self.assertLogs(...) for the dispatch
decision, reservation lifecycle, and sanitization helper.
"""

import logging

from odoo.tests import new_test_user, TransactionCase, tagged

from odoo.addons.connect.models.queue.dispatcher import _sanitize_payload

from odoo.addons.connect.tests.queue.common import set_capacity


@tagged('post_install', '-at_install')
class TestPhase2Observability(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'P2 Obs Domain',
            'subdomain': 'p2obs',
        })
        cls.user = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + 'p2ouser').id,
            'username': 'p2ouser', 'domain': cls.domain.id,
            'sip_enabled': False, 'client_enabled': True,
        })
        cls.agent = cls.env['connect.agent'].create({
            'connect_user_id': cls.user.id,
        })
        set_capacity(cls.env, cls.agent, 'voice', 1)
        cls.queue = cls.env['connect.queue'].create({'name': 'P2 Obs Q'})
        cls.env['connect.agent.queue'].create({
            'agent_id': cls.agent.id, 'queue_id': cls.queue.id,
        })

    def test_dispatch_decision_logged(self):
        """The dispatcher emits an INFO 'event=dispatch' line on every push."""
        with self.assertLogs(
                'odoo.addons.connect.models.queue.dispatcher',
                level=logging.INFO) as captured:
            self.env['connect.task'].create({
                'queue_id': self.queue.id, 'caller_sid': 'CSlogcheck',
            })
        joined = '\n'.join(captured.output)
        self.assertIn('event=dispatch', joined)

    def test_sanitize_payload_redacts_phone(self):
        """Caller phone numbers are redacted; CallSids are loggable."""
        out = _sanitize_payload({
            'caller_number': '+15555550100',
            'CallSid': 'CAabcdef',
            'auth_token': 'secret',
        })
        self.assertTrue(str(out['caller_number']).startswith('<redacted'))
        self.assertEqual(out['CallSid'], 'CAabcdef')
        self.assertTrue(str(out['auth_token']).startswith('<redacted'))

    def test_sanitize_payload_passes_safe_values(self):
        out = _sanitize_payload({
            'task_id': 42, 'state': 'pending',
        })
        self.assertEqual(out['task_id'], 42)
        self.assertEqual(out['state'], 'pending')
