# -*- coding: utf-8 -*-
"""A conversation's texts and their replies land in its contact's chatter."""

from types import SimpleNamespace
from unittest.mock import patch

from odoo.tests import tagged
from odoo.addons.connect_twilio.tests.common import TwilioTestCommon


@tagged('post_install', '-at_install')
class TestSmsChatter(TwilioTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.webhook_user = cls.env.ref('connect.user_connect_webhook')
        cls.account_sid = 'AC' + '4' * 32
        cls.env['connect.settings'].sudo().set_param(
            'account_sid', cls.account_sid)
        cls.shared_phone = '+15550007001'
        cls.line = '+15550007002'
        Partner = cls.env['res.partner']
        cls.ann = Partner.create({'name': 'Ann Chatter', 'phone': cls.shared_phone})
        cls.bob = Partner.create({'name': 'Bob Chatter', 'phone': cls.shared_phone})
        cls.conversation = cls.env['connect.conversation'].get_or_create(
            'sms', cls.line, cls.shared_phone, partner=cls.ann)

    def _chatter(self, partner):
        return ''.join(str(body) for body in partner.message_ids.mapped('body'))

    def test_sent_text_and_reply_post_to_the_contact(self):
        self.assertFalse(
            self.env['res.partner'].get_partner_by_number(self.shared_phone))
        Message = self.env['connect.message']
        sent = SimpleNamespace(
            sid='SMchat1', account_sid='AC', messaging_service_sid=None,
            num_media=0, error_code=None, error_message=None)
        with patch.object(type(self.env['connect.settings']), '_get_message_provider',
                          return_value='twilio'), \
                patch.object(type(Message), 'client_send',
                             side_effect=[False, sent]):
            self.conversation.send_message('hi from the thread')
        Message.with_user(self.webhook_user).receive({
            'AccountSid': self.account_sid,
            'SmsStatus': 'received',
            'MessageSid': 'SMchat2',
            'From': self.shared_phone,
            'To': self.line,
            'Body': 'hi back to the thread',
            'NumMedia': '0',
        })

        texts = Message.sudo().search([('message_sid', 'in', ['SMchat1', 'SMchat2'])])
        self.assertEqual(len(texts), 2)
        self.assertEqual(texts.partner, self.ann)
        self.assertEqual(texts.conversation_id, self.conversation)
        self.assertEqual(
            [(text.res_model, text.res_id) for text in texts],
            [('res.partner', self.ann.id)] * 2)
        chatter = self._chatter(self.ann)
        self.assertIn('hi from the thread', chatter)
        self.assertIn('hi back to the thread', chatter)
        self.assertNotIn('the thread', self._chatter(self.bob))
