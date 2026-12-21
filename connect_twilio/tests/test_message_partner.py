# -*- coding: utf-8 -*-
"""Two contacts share a number; the text still belongs to the one it was sent from."""
from types import SimpleNamespace
from unittest.mock import patch

from odoo.tests import tagged

from .common import TwilioTestCommon


@tagged('post_install', '-at_install')
class TestMessagePartner(TwilioTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.webhook_user = cls.env.ref('connect.user_connect_webhook')
        cls.account_sid = 'AC' + '3' * 32
        cls.env['connect.settings'].sudo().set_param(
            'account_sid', cls.account_sid)
        cls.shared_phone = '+15550005001'
        cls.line = '+15550005002'
        Partner = cls.env['res.partner']
        cls.ann = Partner.create({'name': 'Ann Household', 'phone': cls.shared_phone})
        cls.bob = Partner.create({'name': 'Bob Household', 'phone': cls.shared_phone})

    def setUp(self):
        super().setUp()
        license_model = type(self.env['oduist.license'])
        self.startPatcher(patch.object(license_model, 'check_license', return_value=True))

    def _send_from(self, partner, sid='SMtwout1'):
        sent = SimpleNamespace(
            sid=sid, account_sid='AC', messaging_service_sid=None, num_media=0,
            error_code=None, error_message=None)
        Message = self.env['connect.message']
        with patch.object(type(self.env['connect.settings']), '_get_message_provider',
                          return_value='twilio'), \
                patch.object(type(Message), 'client_send',
                             side_effect=[False, sent]):
            Message.send(
                self.shared_phone, 'hi from us', res_id=partner.id,
                res_model='res.partner', outgoing_callerid=self.line)
        return Message.sudo().search([('message_sid', '=', sid)])

    def _send_earlier(self, partner, sid):
        """A text sent from `partner` an hour before the next one."""
        text = self._send_from(partner, sid=sid)
        self.env.cr.execute(
            "UPDATE connect_message SET create_date = create_date - interval '1 hour' "
            "WHERE id = %s", [text.id])
        text.invalidate_recordset(['create_date'])
        return text

    def _reply(self, body='hi back', sid='SMtwin1'):
        Message = self.env['connect.message']
        Message.with_user(self.webhook_user).receive({
            'AccountSid': self.account_sid,
            'SmsStatus': 'received',
            'MessageSid': sid,
            'From': self.shared_phone,
            'To': self.line,
            'Body': body,
            'NumMedia': '0',
        })
        return Message.sudo().search([('message_sid', '=', sid)])

    def test_send_from_contact_keeps_contact_when_number_shared(self):
        self.assertFalse(
            self.env['res.partner'].get_partner_by_number(self.shared_phone))
        self.assertEqual(self._send_from(self.ann).partner, self.ann)

    def test_reply_inherits_contact_of_answered_text(self):
        self._send_from(self.ann)
        reply = self._reply()
        self.assertEqual(reply.partner, self.ann)
        self.assertEqual((reply.res_model, reply.res_id), ('res.partner', self.ann.id))
        bodies = ''.join(str(b) for b in self.ann.message_ids.mapped('body'))
        self.assertIn('hi back', bodies)

    def test_reply_to_contactless_text_sent_from_a_contact_gets_that_contact(self):
        """An older text with no contact still names the contact it was sent from."""
        self._send_earlier(self.bob, sid='SMtwout0')
        old = self._send_from(self.ann)
        old.partner = False
        reply = self._reply()
        self.assertEqual(reply.partner, self.ann)
        self.assertEqual((reply.res_model, reply.res_id), ('res.partner', self.ann.id))

    def test_shared_number_without_source_creates_no_contact(self):
        """A text from a shared number that answers nothing links no contact."""
        count = self.env['res.partner'].search_count([])
        reply = self._reply(sid='SMtwin2')
        self.assertFalse(reply.partner)
        self.assertFalse(reply.res_model)
        self.assertEqual(self.env['res.partner'].search_count([]), count)

    def test_whatsapp_send_from_contact_keeps_contact_when_number_shared(self):
        Sender = self.env['connect.whatsapp_sender']
        sender = Sender.create({
            'number': self.line, 'status': 'ONLINE', 'no_sync': True})
        sent = SimpleNamespace(
            sid='SMwaout1', account_sid='AC', messaging_service_sid=None,
            num_media=0, error_code=None, error_message=None)
        client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: sent))
        with patch.object(type(self.env['connect.settings']), 'get_client',
                          return_value=client), \
                patch.object(type(Sender), '_whatsapp_capabilities',
                             return_value={'message': True}):
            message = sender.send_whatsapp(
                self.shared_phone, 'hi', res_model='res.partner',
                res_id=self.ann.id, content_sid='HXtest')
        self.assertEqual(message.partner, self.ann)
