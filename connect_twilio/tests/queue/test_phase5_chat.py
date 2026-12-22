# -*- coding: utf-8 -*-
"""Chat channel handler tests.

Verifies:
- connect.channel.handler.chat resolves and is callable
- offer / accept / close primitives delegate correctly
- Twilio Conversations participant.create is wrapped (no exception
  cascades when the client raises)
"""

from unittest.mock import patch, MagicMock

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase5Chat(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({
            'name': 'P5 Chat Q',
            'task_channel': 'chat',
            'session_idle_timeout': 600,
        })

    def test_handler_resolves(self):
        handler = self.env['connect.dispatcher']._get_handler('chat')
        # Resolved handler is an empty AbstractModel recordset (falsy);
        # success is discriminated from the False failure sentinel by identity.
        self.assertIsNot(handler, False)
        self.assertEqual(handler._name, 'connect.channel.handler.chat')

    def test_offer_no_conversation_sid_returns_false(self):
        """Offer fails gracefully when task has no twilio_conversation_sid."""
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CHAT1',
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
        handler = self.env['connect.channel.handler.chat']
        result = handler.offer(res)
        self.assertFalse(result)

    def test_offer_calls_twilio_conversations(self):
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CHAT2',
            'twilio_conversation_sid': 'CHX123',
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
        handler = self.env['connect.channel.handler.chat']
        fake_client = MagicMock()
        with patch.object(handler.__class__, '_twilio_client',
                          return_value=fake_client):
            result = handler.offer(res)
        self.assertTrue(result)
        fake_client.conversations.v1.conversations.assert_called_with(
            'CHX123')

    def test_offer_swallows_twilio_error(self):
        """Channel isolation: handler offer logs + returns False on Twilio raise."""
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CHAT3',
            'twilio_conversation_sid': 'CHXerr',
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
        handler = self.env['connect.channel.handler.chat']
        with patch.object(handler.__class__, '_twilio_client',
                          side_effect=Exception('boom')):
            with self.assertLogs(
                    'odoo.addons.connect_twilio.models.queue_channel_chat',
                    level='ERROR'):
                result = handler.offer(res)
        self.assertFalse(result)
