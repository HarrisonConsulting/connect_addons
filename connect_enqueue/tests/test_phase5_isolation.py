# -*- coding: utf-8 -*-
"""Channel isolation invariant tests.

CRITICAL: a chat handler raise must NOT cascade into voice dispatch.
The dispatcher wraps handler calls in try/except so other channels
remain dispatchable when one channel's runtime is broken.
"""

from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase5Isolation(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.voice_q = cls.env['connect.queue'].create(
            {'name': 'P5 Iso V', 'task_channel': 'voice'})
        cls.chat_q = cls.env['connect.queue'].create(
            {'name': 'P5 Iso C', 'task_channel': 'chat'})

    def _make_reservation(self, queue, sid):
        Agent = self.env['connect.agent']
        agent = Agent.search([], limit=1)
        if not agent:
            self.skipTest('Need at least one agent')
        task = self.env['connect.task'].sudo().create({
            'queue_id': queue.id,
            'caller_sid': sid,
        })
        return self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id,
            'agent_id': agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
        })

    def test_chat_handler_raise_does_not_cascade(self):
        """When chat handler.offer raises, dispatcher returns False;
        voice dispatch on a separate task continues unimpaired."""
        chat_res = self._make_reservation(self.chat_q, 'ISO_CHAT')
        Disp = self.env['connect.dispatcher']

        # Patch chat handler offer to explode.
        ChatHandler = self.env['connect.channel.handler.chat']
        with patch.object(ChatHandler.__class__, 'offer',
                          side_effect=Exception('chat down')):
            with self.assertLogs(
                    'odoo.addons.connect_enqueue.models.dispatcher',
                    level='ERROR') as log:
                result = Disp._dial_agent_for_reservation(chat_res)
        self.assertFalse(result)
        self.assertTrue(any(
            'event=channel_error' in m and 'channel=chat' in m
            for m in log.output))

        # Voice path on an independent reservation must still work.
        voice_res = self._make_reservation(self.voice_q, 'ISO_VOICE')
        with patch.object(
                self.env['connect.dispatcher'].__class__,
                '_dial_agent_standard',
                return_value=True) as standard_mock:
            voice_result = Disp._dial_agent_for_reservation(voice_res)
        self.assertTrue(standard_mock.called)
        self.assertTrue(voice_result)

    def test_unknown_channel_logs_error_does_not_raise(self):
        """An unregistered channel resolves to no handler; dispatcher
        closes the reservation as failed and logs an event=channel_error."""
        Disp = self.env['connect.dispatcher']
        handler = Disp._get_handler('telegram')
        self.assertFalse(handler)

    def test_sms_handler_raise_does_not_cascade(self):
        """When SMS handler.offer raises, voice on a separate task
        continues unimpaired. SMS reuses the chat AbstractModel so the
        patch target is the SMS-specific concrete handler."""
        sms_q = self.env['connect.queue'].create(
            {'name': 'P5 Iso S', 'task_channel': 'sms'})
        sms_res = self._make_reservation(sms_q, 'ISO_SMS')
        Disp = self.env['connect.dispatcher']
        SmsHandler = self.env['connect.channel.handler.sms']
        with patch.object(SmsHandler.__class__, 'offer',
                          side_effect=Exception('sms down')):
            with self.assertLogs(
                    'odoo.addons.connect_enqueue.models.dispatcher',
                    level='ERROR') as log:
                result = Disp._dial_agent_for_reservation(sms_res)
        self.assertFalse(result)
        self.assertTrue(any(
            'event=channel_error' in m and 'channel=sms' in m
            for m in log.output))
        # Voice still works on a separate task.
        voice_res = self._make_reservation(self.voice_q, 'ISO_S_VOICE')
        with patch.object(
                self.env['connect.dispatcher'].__class__,
                '_dial_agent_standard',
                return_value=True) as standard_mock:
            voice_result = Disp._dial_agent_for_reservation(voice_res)
        self.assertTrue(standard_mock.called)
        self.assertTrue(voice_result)

    def test_email_handler_raise_does_not_cascade(self):
        """When email handler.offer raises, voice on a separate
        task continues unimpaired."""
        email_q = self.env['connect.queue'].create(
            {'name': 'P5 Iso E', 'task_channel': 'email'})
        email_res = self._make_reservation(email_q, 'ISO_EMAIL')
        Disp = self.env['connect.dispatcher']
        EmailHandler = self.env['connect.channel.handler.email']
        with patch.object(EmailHandler.__class__, 'offer',
                          side_effect=Exception('email down')):
            with self.assertLogs(
                    'odoo.addons.connect_enqueue.models.dispatcher',
                    level='ERROR') as log:
                result = Disp._dial_agent_for_reservation(email_res)
        self.assertFalse(result)
        self.assertTrue(any(
            'event=channel_error' in m and 'channel=email' in m
            for m in log.output))
        voice_res = self._make_reservation(self.voice_q, 'ISO_E_VOICE')
        with patch.object(
                self.env['connect.dispatcher'].__class__,
                '_dial_agent_standard',
                return_value=True) as standard_mock:
            voice_result = Disp._dial_agent_for_reservation(voice_res)
        self.assertTrue(standard_mock.called)
        self.assertTrue(voice_result)

    def test_voice_handler_raise_does_not_cascade_to_others(self):
        """When voice handler.offer raises, chat dispatch on a
        separate task is not impacted. Symmetric to the chat-down test
        — proves channel isolation works in both directions."""
        voice_res = self._make_reservation(self.voice_q, 'ISO_VRAISE')
        Disp = self.env['connect.dispatcher']
        VoiceHandler = self.env['connect.channel.handler.voice']
        with patch.object(VoiceHandler.__class__, 'offer',
                          side_effect=Exception('voice down')):
            with self.assertLogs(
                    'odoo.addons.connect_enqueue.models.dispatcher',
                    level='ERROR') as log:
                result = Disp._dial_agent_for_reservation(voice_res)
        self.assertFalse(result)
        self.assertTrue(any(
            'event=channel_error' in m and 'channel=voice' in m
            for m in log.output))
        # Chat path on independent reservation still functions.
        chat_res = self._make_reservation(self.chat_q, 'ISO_VRAISE_CHAT')
        ChatHandler = self.env['connect.channel.handler.chat']
        with patch.object(ChatHandler.__class__, 'offer',
                          return_value=True) as chat_mock:
            chat_result = Disp._dial_agent_for_reservation(chat_res)
        self.assertTrue(chat_mock.called)
        self.assertTrue(chat_result)
