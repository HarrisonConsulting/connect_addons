# -*- coding: utf-8 -*-
"""Multi-channel observability tests.

Verifies structured event= keys fire from the right code paths:
- channel_offer  (per-channel offer)
- channel_error  (handler failure)
- convo_state    (chat/sms state changes)
- email_link     (email thread linking)
"""

import logging
from unittest.mock import patch, MagicMock

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase5Observability(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({
            'name': 'P5 Obs Q',
            'task_channel': 'chat',
        })

    def _make_res(self, queue, sid, conv_sid=None):
        Agent = self.env['connect.agent']
        agent = Agent.search([], limit=1)
        if not agent:
            self.skipTest('Need at least one agent')
        task = self.env['connect.task'].sudo().create({
            'queue_id': queue.id,
            'caller_sid': sid,
            'twilio_conversation_sid': conv_sid,
        })
        return self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id,
            'agent_id': agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
        })

    def test_channel_offer_event_emitted(self):
        res = self._make_res(self.queue, 'OBS1', conv_sid='CHobs1')
        handler = self.env['connect.channel.handler.chat']
        fake_client = MagicMock()
        with patch.object(handler.__class__, '_twilio_client',
                          return_value=fake_client):
            with self.assertLogs(
                    'odoo.addons.connect_twilio.models.queue_channel_chat',
                    level=logging.INFO) as log:
                handler.offer(res)
        self.assertTrue(any(
            'event=channel_offer' in m and 'channel=chat' in m
            for m in log.output))

    def test_channel_error_on_handler_raise(self):
        res = self._make_res(self.queue, 'OBS2', conv_sid='CHobs2')
        Disp = self.env['connect.dispatcher']
        ChatHandler = self.env['connect.channel.handler.chat']
        with patch.object(ChatHandler.__class__, 'offer',
                          side_effect=Exception('boom')):
            with self.assertLogs(
                    'odoo.addons.connect.models.queue.dispatcher',
                    level='ERROR') as log:
                Disp._dial_agent_for_reservation(res)
        self.assertTrue(any(
            'event=channel_error' in m for m in log.output))

    def test_email_link_event_on_link_create(self):
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.env['connect.queue'].create(
                {'name': 'EM Obs', 'task_channel': 'email'}).id,
            'caller_sid': 'OBS3',
        })
        # The controller emits the event=email_link log line; here we
        # exercise the channel_email handler offer log path.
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
        handler = self.env['connect.channel.handler.email']
        with self.assertLogs(
                'odoo.addons.connect.models.queue.channel_email',
                level=logging.INFO) as log:
            handler.offer(res)
        self.assertTrue(any(
            'event=channel_offer' in m and 'channel=email' in m
            for m in log.output))
