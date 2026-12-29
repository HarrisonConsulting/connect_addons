# -*- coding: utf-8 -*-
"""Messages: replay, stored XSS, media trust, send access checks."""
from types import SimpleNamespace
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged, new_test_user

from .common import VoiceTelTestCommon

XSS = '<img src=x onerror=alert(1)>'


@tagged('post_install', '-at_install')
class TestVoiceTelMessage(VoiceTelTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.webhook_user = cls.env.ref('connect.user_connect_webhook')
        cls.account_sid = 'AC' + '1' * 32
        settings = cls.env['connect.settings'].sudo()
        settings.set_param('voicetel_account_sid', cls.account_sid)
        settings.set_param('voicetel_auto_sync', False)
        cls.partner = cls.env['res.partner'].create({
            'name': 'SMS Sender', 'phone': '+15550007777'})

    def _params(self, sid, body='hello', **extra):
        params = {
            'AccountSid': self.account_sid,
            'SmsStatus': 'received',
            'MessageSid': sid,
            'From': '+15550007777',
            'To': '+15550001111',
            'Body': body,
            'NumMedia': '0',
        }
        params.update(extra)
        return params

    def _receive(self, params):
        return self.env['connect.message'].with_user(
            self.webhook_user).voicetel_receive(params)

    def test_replayed_message_sid_is_stored_once(self):
        self._receive(self._params('SMreplay0001'))
        self._receive(self._params('SMreplay0001'))
        self.assertEqual(self.env['connect.message'].sudo().search_count(
            [('message_sid', '=', 'SMreplay0001')]), 1)

    def test_inbound_body_is_escaped_in_chatter(self):
        self._receive(self._params('SMxss0001', body=XSS))
        message = self.env['connect.message'].sudo().search(
            [('message_sid', '=', 'SMxss0001')], limit=1)
        self.assertTrue(message.res_model and message.res_id)
        record = self.env[message.res_model].sudo().browse(message.res_id)
        bodies = ''.join(str(b) for b in record.message_ids.mapped('body'))
        self.assertNotIn('<img src=x', bodies)
        self.assertIn('&lt;img', bodies)

    def _message(self, sid):
        return self.env['connect.message'].sudo().search(
            [('message_sid', '=', sid)], limit=1)

    def test_untrusted_media_item_is_dropped(self):
        self._receive(self._params(
            'SMmedia0001', NumMedia='1',
            MediaUrl0='https://evil.example.com/a.jpg',
            MediaContentType0='image/jpeg'))
        message = self._message('SMmedia0001')
        self.assertTrue(message)
        self.assertFalse(message.media_ids)
        self.assertFalse(message.media_widget)

    def test_every_trusted_media_item_is_kept(self):
        host = self.env['connect.settings']._voicetel_api_host()
        first = 'https://%s/media/a.jpg' % host
        second = 'https://%s/media/b.mp3' % host
        self._receive(self._params(
            'SMmedia0002', NumMedia='3',
            MediaUrl0=first, MediaContentType0='image/jpeg',
            MediaUrl1='https://evil.example.com/x.jpg', MediaContentType1='image/jpeg',
            MediaUrl2=second, MediaContentType2='audio/mpeg'))
        media = self._message('SMmedia0002').media_ids
        self.assertEqual(media.mapped('media_url'), [first, second])
        self.assertEqual(media.mapped('content_type'), ['image/jpeg', 'audio/mpeg'])

    def test_chatter_shows_our_media_route_not_the_carrier_url(self):
        host = self.env['connect.settings']._voicetel_api_host()
        url = 'https://%s/media/a.jpg' % host
        self._receive(self._params(
            'SMmedia0003', NumMedia='1', MediaUrl0=url, MediaContentType0='image/jpeg'))
        message = self._message('SMmedia0003')
        record = self.env[message.res_model].sudo().browse(message.res_id)
        bodies = ''.join(str(b) for b in record.message_ids.mapped('body'))
        self.assertIn('/connect/message/media/%d' % message.media_ids.id, bodies)
        self.assertNotIn(url, bodies)

    def test_voicetel_media_is_archived_only(self):
        host = self.env['connect.settings']._voicetel_api_host()
        self._receive(self._params(
            'SMmedia0004', NumMedia='1',
            MediaUrl0='https://%s/media/a.jpg' % host, MediaContentType0='image/jpeg'))
        self.assertFalse(self._message('SMmedia0004').media_ids._provider_owns_copy())

    def test_failure_is_raised_for_a_retry(self):
        with patch.object(type(self.env['res.partner']), 'get_partner_by_number',
                          side_effect=RuntimeError('db down')), \
                self.assertRaises(RuntimeError):
            self._receive(self._params('SMfail0001'))

    def test_direction_uses_own_numbers(self):
        self.env['connect.voicetel.number'].create(
            {'phone_number': '+15550001111', 'sid': 'PNown'})
        self.assertIn('+15550001111', self.env['connect.message']._own_numbers())


@tagged('post_install', '-at_install')
class TestVoiceTelMessageSend(VoiceTelTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['connect.settings'].sudo().set_param('voicetel_auto_sync', False)
        CallerId = cls.env['connect.voicetel.outgoing_callerid'].with_context(
            skip_validation=True)
        cls.mine = CallerId.create({
            'number': '+15550003001', 'friendly_name': 'mine',
            'callerid_type': 'number', 'sid': 'PNmine'})
        cls.other = CallerId.create({
            'number': '+15550003002', 'friendly_name': 'other',
            'callerid_type': 'number', 'sid': 'PNother'})
        cls.user = new_test_user(
            cls.env, login='vt_sms_sender',
            groups='base.group_user,connect.group_user')
        cls.connect_user = cls._create_connect_user(
            'vt_sms_sender_cu', voicetel_outgoing_callerid=cls.mine.id)
        cls.connect_user.user = cls.user
        cls.private_partner = cls.env['res.partner'].create({'name': 'Private'})

    def _send(self, **kwargs):
        sent = SimpleNamespace(
            sid='SMsent', account_sid='AC', num_media=0,
            error_code=None, error_message=None)
        Message = self.env['connect.message'].with_user(self.user)
        with patch.object(type(self.env['connect.settings']), '_get_message_provider',
                          return_value='voicetel'), \
                patch.object(type(self.env['connect.message']), 'voicetel_client_send',
                             return_value=sent) as client_send:
            Message.send('+15559990000', XSS, **kwargs)
        return client_send

    def test_cannot_send_from_someone_elses_number(self):
        with self.assertRaises(AccessError):
            self._send(outgoing_callerid=self.other.number)

    def test_can_send_from_own_number(self):
        client_send = self._send(outgoing_callerid=self.mine.number)
        client_send.assert_called_once()

    def test_cannot_attach_to_an_unreadable_record(self):
        rule_model = self.env.ref('base.model_res_partner')
        self.env['ir.rule'].create({
            'name': 'hide private partner', 'model_id': rule_model.id,
            'domain_force': "[('id', '!=', %d)]" % self.private_partner.id,
            'groups': [(4, self.env.ref('base.group_user').id)],
        })
        with self.assertRaises(AccessError):
            self._send(res_model='res.partner', res_id=self.private_partner.id)

    def _provider(self, provider):
        return patch.object(type(self.env['connect.settings']), '_get_message_provider',
                            return_value=provider)

    def _failed(self, **values):
        return self.env['connect.message'].create({
            'to_number': '+15559990000', 'from_number': self.mine.number,
            'body': 'Retry me', 'status': 'failed', **values})

    def test_retry_sends_through_voicetel_when_it_is_the_provider(self):
        failed = self._failed(voicetel_account_sid='AC') | self._failed()
        with self._provider('voicetel'), \
                patch.object(type(self.env['connect.message']), 'send') as send:
            failed.action_retry()
        self.assertEqual(send.call_count, 2)

    def test_retry_hands_over_when_another_provider_sends(self):
        failed = self._failed()
        with self._provider('another'), \
                patch.object(type(self.env['connect.message']), 'send') as send:
            failed.action_retry()
        send.assert_not_called()

    def test_retry_refuses_a_voicetel_message_for_another_provider(self):
        failed = self._failed(voicetel_account_sid='AC')
        with self._provider('another'), \
                patch.object(type(self.env['connect.message']), 'send') as send, \
                self.assertRaisesRegex(ValidationError, 'original messaging provider'):
            failed.action_retry()
        send.assert_not_called()

    def test_retry_refuses_a_selection_that_mixes_providers(self):
        Message = self.env['connect.message']
        if 'messaging_service_sid' not in Message._fields:
            self.skipTest('Needs a second messaging provider.')
        mixed = self._failed(voicetel_account_sid='AC') | self._failed(account_sid='AC' + '3' * 32)
        for provider in ('voicetel', 'twilio'):
            with self.subTest(provider=provider), self._provider(provider), \
                    patch.object(type(Message), 'send') as send:
                with self.assertRaisesRegex(ValidationError, 'original messaging provider'):
                    mixed.action_retry()
                send.assert_not_called()

    def test_retry_raises_a_send_gate_refusal_without_logging_a_failure(self):
        class GateRefusal(UserError):
            """Stands in for another provider's send gate refusal."""

        failed = self.env['connect.message'].create({
            'to_number': '+15559990000', 'from_number': self.mine.number,
            'body': 'Retry me', 'status': 'failed'})
        with self._provider('voicetel'), \
                patch.object(type(self.env['connect.message']), 'send',
                             side_effect=GateRefusal('refused')), \
                self.assertNoLogs('odoo.addons.connect_voicetel.models.message', 'ERROR'), \
                self.assertRaises(GateRefusal):
            failed.action_retry()


@tagged('post_install', '-at_install')
class TestVoiceTelMessageContact(VoiceTelTestCommon):
    """Two contacts share a number; the text still belongs to the one it was sent from."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.webhook_user = cls.env.ref('connect.user_connect_webhook')
        cls.account_sid = 'AC' + '2' * 32
        settings = cls.env['connect.settings'].sudo()
        settings.set_param('voicetel_account_sid', cls.account_sid)
        settings.set_param('voicetel_auto_sync', False)
        cls.shared_phone = '+15550004001'
        cls.line = cls.env['connect.voicetel.outgoing_callerid'].with_context(
            skip_validation=True).create({
                'number': '+15550004002', 'friendly_name': 'line',
                'callerid_type': 'number', 'sid': 'PNline',
                'is_default': True})
        Partner = cls.env['res.partner']
        cls.ann = Partner.create({'name': 'Ann Household', 'phone': cls.shared_phone})
        cls.bob = Partner.create({'name': 'Bob Household', 'phone': cls.shared_phone})

    def _send_from(self, partner, sid='SMout1'):
        sent = SimpleNamespace(
            sid=sid, account_sid='AC', num_media=0,
            error_code=None, error_message=None)
        Message = self.env['connect.message']
        with patch.object(type(self.env['connect.settings']), '_get_message_provider',
                          return_value='voicetel'), \
                patch.object(type(Message), 'voicetel_client_send', return_value=sent):
            Message.send(
                self.shared_phone, 'hi from us', res_id=partner.id,
                res_model='res.partner', outgoing_callerid=self.line.number)
        return Message.sudo().search([('message_sid', '=', sid)])

    def test_a_national_number_is_sent_in_international_form_or_refused(self):
        self.env.company.country_id = self.env.ref('base.us')
        self.ann.country_id = self.env.ref('base.uk')
        sent = SimpleNamespace(sid='SMnational', account_sid='AC', num_media=0, error_code=None, error_message=None)
        Message = self.env['connect.message']
        with patch.object(type(self.env['connect.settings']), '_get_message_provider', return_value='voicetel'), \
                patch.object(type(Message), 'voicetel_client_send', autospec=True, return_value=sent) as carrier:
            message = Message.send('020 7946 0018', 'hi', res_model='res.partner', res_id=self.ann.id,
                                   outgoing_callerid=self.line.number)
            self.assertEqual((carrier.call_args.args[1], message.to_number), ('+442079460018',) * 2)
            Message.send('(202) 555-0143', 'hi', outgoing_callerid=self.line.number)
            self.assertEqual(carrier.call_args.args[1], '+12025550143')
            carrier.reset_mock()
            self.env.company.country_id = self.env.ref('base.uk')
            for typed in ('(202) 555-0143', '12345', '+12025550143 x4'):
                with self.subTest(typed=typed), self.assertRaises(ValidationError):
                    Message.send(typed, 'hi', outgoing_callerid=self.line.number)
            carrier.assert_not_called()

    def _send_earlier(self, partner, sid):
        """A text sent from `partner` an hour before the next one."""
        text = self._send_from(partner, sid=sid)
        self.env.cr.execute(
            "UPDATE connect_message SET create_date = create_date - interval '1 hour' "
            "WHERE id = %s", [text.id])
        text.invalidate_recordset(['create_date'])
        return text

    def _reply(self, body='hi back', sid='SMin1'):
        Message = self.env['connect.message']
        Message.with_user(self.webhook_user).voicetel_receive({
            'AccountSid': self.account_sid,
            'SmsStatus': 'received',
            'MessageSid': sid,
            'From': self.shared_phone,
            'To': self.line.number,
            'Body': body,
            'NumMedia': '0',
        })
        return Message.sudo().search([('message_sid', '=', sid)])

    def test_send_from_contact_keeps_contact_when_number_shared(self):
        self.assertFalse(
            self.env['res.partner'].get_partner_by_number(self.shared_phone))
        sent = self._send_from(self.ann)
        self.assertEqual(sent.partner, self.ann)

    def test_reply_inherits_contact_of_answered_text(self):
        self._send_from(self.ann)
        reply = self._reply()
        self.assertEqual(reply.partner, self.ann)
        self.assertEqual((reply.res_model, reply.res_id), ('res.partner', self.ann.id))
        bodies = ''.join(str(b) for b in self.ann.message_ids.mapped('body'))
        self.assertIn('hi back', bodies)
        self.assertNotIn('hi back', ''.join(
            str(b) for b in self.bob.message_ids.mapped('body')))

    def test_reply_to_contactless_text_sent_from_a_contact_gets_that_contact(self):
        """An older text with no contact still names the contact it was sent from."""
        self._send_earlier(self.bob, sid='SMout0')
        old = self._send_from(self.ann)
        old.partner = False
        reply = self._reply()
        self.assertEqual(reply.partner, self.ann)
        self.assertEqual((reply.res_model, reply.res_id), ('res.partner', self.ann.id))

    def test_shared_number_without_source_creates_no_contact(self):
        """A text from a shared number that answers nothing links no contact."""
        count = self.env['res.partner'].search_count([])
        reply = self._reply(sid='SMin2')
        self.assertFalse(reply.partner)
        self.assertFalse(reply.res_model)
        self.assertEqual(self.env['res.partner'].search_count([]), count)
