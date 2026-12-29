# -*- coding: utf-8 -*-
"""Two contacts share a number; the text still belongs to the one it was sent from."""
import json
from unittest.mock import patch

from twilio.http.response import Response
from twilio.rest import Client

from odoo.exceptions import ValidationError
from odoo.tests import new_test_user, tagged

from ..models.message import ConnectMessage
from .common import TwilioTestCommon


@tagged('post_install', '-at_install')
class TestMessagePartner(TwilioTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.webhook_user = cls.env.ref('connect.user_connect_webhook')
        cls.account_sid = 'AC' + '3' * 32
        settings = cls.env['connect.settings'].sudo()
        for field, value in {
            'account_sid': cls.account_sid, 'auth_token': 'fixture', 'twilio_auto_sync': False,
            'twilio_region': 'us1', 'number_search_operation': '=',
        }.items():
            settings.set_param(field, value)
        cls.shared_phone = '+15550005001'
        cls.line = '+15550005002'
        Partner = cls.env['res.partner']
        cls.ann = Partner.create({'name': 'Ann Household', 'phone': cls.shared_phone})
        cls.bob = Partner.create({'name': 'Bob Household', 'phone': cls.shared_phone})

    def setUp(self):
        super().setUp()
        client = Client(self.account_sid, 'fixture')
        self.startPatcher(patch.object(client.http_client, 'request', side_effect=self._carrier))
        settings = type(self.env['connect.settings'])
        self.startPatcher(patch.object(settings, 'get_client', return_value=client))
        self.startPatcher(patch.object(settings, '_get_message_provider', return_value='twilio'))

    def _carrier(self, method, url, data=None, **kwargs):
        body = data or {}
        return Response(201, json.dumps({
            'sid': self.next_sid, 'account_sid': self.account_sid, 'status': 'queued', 'num_media': '0',
            'to': body.get('To'), 'from': body.get('From'), 'body': body.get('Body'),
            'messaging_service_sid': body.get('MessagingServiceSid')}))

    def _send_from(self, record, sid='SM' + '1' * 32):
        self.next_sid = sid
        Message = self.env['connect.message']
        Message.send(
            self.shared_phone, 'hi from us', res_id=record.id,
            res_model=record._name, outgoing_callerid=self.line)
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

    def test_send_from_another_contact_keeps_that_contact(self):
        """A text sent from a job contact to a number someone else holds belongs to the job contact."""
        self.bob.phone = False
        self.bob.flush_recordset()
        site = self.env['res.partner'].create({'name': 'Job site'})
        self.assertEqual(self.env['res.partner'].get_partner_by_number(self.shared_phone), self.ann)
        self.assertEqual(self._send_from(site).partner, site)

    def test_an_employee_who_may_only_read_a_contact_texts_them(self):
        clerk = new_test_user(self.env, login='texting-clerk', groups='base.group_user,connect.group_user')
        self.assertFalse(self.ann.with_user(clerk).has_access('write'))
        self.next_sid = 'SM' + '5' * 32
        self.env['connect.message'].with_user(clerk).send(
            self.shared_phone, 'hi from us', res_id=self.ann.id, res_model='res.partner',
            outgoing_callerid=self.line)
        sent = self.env['connect.message'].sudo().search([('message_sid', '=', self.next_sid)])
        self.assertEqual((sent.partner, sent.sender_user), (self.ann, clerk))
        self.assertIn('hi from us', ''.join(str(b) for b in self.ann.message_ids.mapped('body')))

    def test_a_number_in_national_form_is_texted_in_international_form(self):
        self.env.company.country_id = self.env.ref('base.us')
        self.env.user.partner_id.country_id = self.env.ref('base.us')
        self.next_sid = 'SM' + '6' * 32
        sent = self.env['connect.message'].send(
            '(202) 555-0143', 'hi from us', outgoing_callerid=self.line)
        self.assertEqual(sent.to_number, '+12025550143')

    def test_a_national_number_is_read_in_its_contacts_country(self):
        self.env.company.country_id = self.env.user.partner_id.country_id = self.env.ref('base.us')
        self.ann.country_id = self.env.ref('base.uk')
        self.next_sid = 'SM' + '8' * 32
        sent = self.env['connect.message'].send(
            '020 7946 0018', 'hi from us', res_model='res.partner', res_id=self.ann.id, outgoing_callerid=self.line)
        self.assertEqual(sent.to_number, '+442079460018')

    def test_a_national_number_in_an_unknown_country_is_refused(self):
        self.env.company.country_id = self.env.user.partner_id.country_id = self.env.ref('base.uk')
        self.ann.country_id = False
        with patch.object(type(self), '_carrier') as carrier, self.assertRaisesRegex(ValidationError, 'country code'):
            self.env['connect.message'].send(
                '020 7946 0018', 'hi', res_model='res.partner', res_id=self.ann.id, outgoing_callerid=self.line)
        carrier.assert_not_called()

    def test_only_a_plus_and_digits_reach_the_carrier(self):
        self.env.company.country_id = self.env.ref('base.us')
        for typed in ('+1 202 555 0143 x42', 'sip:ann@example.com', '12345', 'ann', ''):
            with self.subTest(typed=typed), patch.object(type(self), '_carrier') as carrier, \
                    self.assertRaises(ValidationError):
                self.env['connect.message'].send(typed, 'hi', outgoing_callerid=self.line)
            carrier.assert_not_called()

    def test_a_failed_whatsapp_text_without_a_registration_can_be_retried(self):
        """A text recorded before registrations were kept names none."""
        self.env['connect.whatsapp_sender'].create({'number': self.line, 'status': 'ONLINE'}).sid = 'XE' + '7' * 32
        failed = self.env['connect.message'].sudo().create({
            'message_sid': 'SM' + '7' * 32, 'account_sid': self.account_sid, 'message_type': 'WhatsApp',
            'status': 'failed', 'from_number': self.line, 'to_number': self.shared_phone,
            'body': 'hi', 'sender_user': self.env.uid, 'res_model': 'res.partner', 'res_id': self.ann.id})
        with patch.object(type(failed), 'send') as send:
            ConnectMessage.action_retry(failed)
        self.assertEqual(send.call_args.kwargs['recipient'], self.shared_phone)
        self.assertTrue(send.call_args.kwargs['whatsapp'])

    def test_reply_inherits_contact_of_answered_text(self):
        self._send_from(self.ann)
        reply = self._reply()
        self.assertEqual(reply.partner, self.ann)
        self.assertEqual((reply.res_model, reply.res_id), ('res.partner', self.ann.id))
        bodies = ''.join(str(b) for b in self.ann.message_ids.mapped('body'))
        self.assertIn('hi back', bodies)

    def test_reply_to_contactless_text_sent_from_a_contact_gets_that_contact(self):
        """An older text with no contact still names the contact it was sent from."""
        self._send_earlier(self.bob, sid='SM' + '0' * 32)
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
        sender = self.env['connect.whatsapp_sender'].create({'number': self.line, 'status': 'ONLINE'})
        template = self.env['connect.message_content_template'].with_context(skip_twilio_create=True).create({
            'sid': 'HX' + '4' * 32, 'friendly_name': 'greeting', 'language': self.env.ref('base.lang_en').id,
            'content_type': 'twilio/text', 'body': 'hi', 'status': 'approved'})
        self.next_sid = 'SM' + '2' * 32
        with patch.object(type(sender), '_whatsapp_capabilities', return_value={'message': True}):
            message = sender.send_whatsapp(
                self.shared_phone, 'hi', res_model='res.partner',
                res_id=self.ann.id, content_sid=template.sid)
        self.assertEqual(message.partner, self.ann)
