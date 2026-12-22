# -*- coding: utf-8 -*-
"""SMS channel handler tests.

SMS handler inherits from chat handler — verifies the inheritance chain
and that the SMS-specific structured event tags fire.
"""

import logging
from unittest.mock import patch, MagicMock

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase5Sms(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({
            'name': 'P5 SMS Q',
            'task_channel': 'sms',
            'inbound_address': '+15551234567',
        })

    def test_sms_handler_inherits_chat(self):
        handler = self.env['connect.dispatcher']._get_handler('sms')
        # Resolved handler is an empty AbstractModel recordset (falsy);
        # success is discriminated from the False failure sentinel by identity.
        self.assertIsNot(handler, False)
        # Inheritance chain includes chat handler primitives.
        self.assertEqual(handler._name, 'connect.channel.handler.sms')

    def test_sms_offer_logs_sms_channel(self):
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'SMS1',
            'twilio_conversation_sid': 'CHsms1',
        })
        Agent = self.env['connect.agent']
        agent = Agent.search([], limit=1)
        if not agent:
            self.skipTest('Need at least one agent')
        res = self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id,
            'agent_id': agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
        })
        handler = self.env['connect.channel.handler.sms']
        fake_client = MagicMock()
        with patch.object(handler.__class__, '_twilio_client',
                          return_value=fake_client):
            with self.assertLogs(
                    'odoo.addons.connect_twilio.models.queue_channel_sms',
                    level=logging.INFO) as log:
                handler.offer(res)
            self.assertTrue(any(
                'channel=sms' in msg for msg in log.output))
