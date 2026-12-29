"""STOP, from the signed webhook to every way Connect hands Twilio a text. Only Twilio's HTTP is replaced."""

import base64
import json
from unittest.mock import patch

from twilio.http.http_client import TwilioHttpClient
from twilio.http.response import Response

from odoo import SUPERUSER_ID
from odoo.addons.connect.system_parameters import set_system_param
from odoo.exceptions import ValidationError
from odoo.tests import tagged

from ..models.messaging_consent import STOP
from .common import fixture_number
from .test_message_webhook import LINE, PNG, MessageWebhookCase, key

CUSTOMER = '+12025550161'
OTHER_LINE = fixture_number(73)
REFUSED = 'opted out'


class StopGateCase(MessageWebhookCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        set_system_param(cls.env, 'connect.api_url', 'https://odoo.example.org/')
        cls.settings.invalidate_model(['api_url'])
        cls.env['connect.twilio.number'].create({'phone_number': OTHER_LINE})
        cls.env['connect.twilio.outgoing_callerid'].search([]).is_default = False
        cls.env['connect.twilio.outgoing_callerid'].create([
            {'friendly_name': number, 'number': number, 'callerid_type': 'number', 'is_default': number == LINE,
             'twilio_account_sid': cls.account} for number in (LINE, OTHER_LINE)])
        cls.partner.phone = CUSTOMER
        cls.reader.group_ids += cls.env.ref('connect.group_admin')

    def setUp(self):
        super().setUp()
        self.sent = []
        self.startPatcher(patch.object(TwilioHttpClient, 'request', self._carrier))
        self.startPatcher(patch.object(type(self.settings), '_get_message_provider', return_value='twilio'))

    def _carrier(self, method, url, params=None, data=None, **kwargs):
        if method != 'POST' or not url.endswith('/Messages.json'):
            raise AssertionError((method, url))
        self.sent.append(dict(data))
        return Response(201, json.dumps({
            'sid': key('SM'), 'account_sid': self.account, 'status': 'queued', 'to': data['To'],
            'from': data.get('From'), 'direction': 'outbound-api', 'num_media': '0',
            'error_code': None, 'error_message': None}))

    def _text(self, *args, sender=CUSTOMER, **kwargs):
        return super()._text(*args, sender=sender, **kwargs)

    def _start(self):
        # Twilio dates both texts: the START was sent last.
        with patch.object(type(self.messages), '_twilio_start_overtaken', return_value=False):
            self._text('START', OptOutType='START')

    def _compose(self, **values):
        composer = self.env['sms.composer'].with_user(self.reader).with_context(
            default_res_model='res.partner', default_res_id=self.partner.id,
            default_composition_mode='comment', default_recipient_single_number_itf=CUSTOMER,
            default_outgoing_callerid=LINE).create({'body': 'By hand', **values})
        return composer.action_send_sms()

    def _automatic(self, line=LINE, to=CUSTOMER):
        return self.env['connect.message'].with_user(SUPERUSER_ID).send(
            to, 'Your order is ready', outgoing_callerid=line, whatsapp=False)

    def _refuses(self, call, *args, **kwargs):
        before = len(self.sent)
        with self.assertRaisesRegex(ValidationError, REFUSED):
            call(*args, **kwargs)
        self.assertEqual(len(self.sent), before)


@tagged('post_install', '-at_install')
class TestStopGate(StopGateCase):

    def test_every_way_out_works_before_a_stop(self):
        self._compose()
        self._automatic()
        self.assertEqual([(row['To'], row['From']) for row in self.sent], [(CUSTOMER, LINE)] * 2)

    def test_a_reply_by_hand_is_not_sent(self):
        self._text('STOP')
        self._refuses(self._compose)

    def test_a_template_is_not_sent(self):
        template = self.env['sms.template'].create({
            'name': 'Reminder', 'body': 'Hello {{ object.name }}',
            'model_id': self.env['ir.model']._get_id('res.partner')})
        self._text('STOP')
        self._refuses(self._compose, template_id=template.id, body='Hello')

    def test_an_automatic_text_is_not_sent(self):
        self._text('STOP')
        self._refuses(self._automatic)

    def test_a_text_to_many_is_not_sent(self):
        self._text('STOP')
        composer = self.env['sms.composer'].with_user(self.reader).with_context(
            active_model='res.partner', active_ids=self.partner.ids).create({
                'composition_mode': 'mass', 'res_model': 'res.partner', 'res_ids': str(self.partner.ids),
                'body': 'To many', 'mass_force_send': True})
        with self.assertRaises(ValidationError):
            composer.action_send_sms()
        self.assertFalse(self.sent)

    def test_a_retry_is_not_sent(self):
        failed = self._sent(self.partner, to_number=CUSTOMER, status='failed', error_code='30003')
        self._text('STOP')
        self._refuses(failed.with_user(self.reader).action_retry)
        self.assertFalse(failed.twilio_retried)

    def test_a_picture_waiting_to_go_out_is_not_sent(self):
        self.settings.set_param('twilio_allow_uploads', True)
        composer = self.env['sms.composer'].with_user(self.reader).with_context(
            default_res_model='res.partner', default_res_id=self.partner.id,
            default_composition_mode='comment', default_recipient_single_number_itf=CUSTOMER,
            default_outgoing_callerid=LINE).create({'body': 'Picture'})
        composer.twilio_upload_ids = self.env['ir.attachment'].with_user(self.reader).create({
            'name': 'photo.png', 'datas': base64.b64encode(PNG), 'res_model': 'sms.composer', 'res_id': composer.id})
        held = []
        message = type(self.env['connect.message'])
        with patch.object(message, '_twilio_after_commit', lambda msg, payload: held.append((msg, payload))):
            composer.action_send_sms()
        self._text('STOP')
        picture, payload = held[0]
        picture.sudo()._twilio_submit_files(payload)
        self.assertEqual(picture.status, 'failed')
        self.assertFalse(self.sent)

    def test_every_opt_out_word_counts(self):
        for number, word in enumerate(sorted(STOP), 80):
            customer = fixture_number(number)
            self._text(' %s ' % word.lower(), sender=customer)
            self._refuses(self._automatic, to=customer)

    def test_start_opens_the_number_again(self):
        self._text('STOP')
        self._refuses(self._automatic)
        self._start()
        self._automatic()
        self.assertEqual(len(self.sent), 1)

    def test_a_stop_binds_the_number_it_was_sent_to(self):
        self._text('STOP')
        self._automatic(line=OTHER_LINE)
        self.assertEqual([row['From'] for row in self.sent], [OTHER_LINE])
        self._refuses(self._automatic)

    def test_another_company_follows_the_same_number(self):
        self._text('STOP')
        elsewhere = self.env['connect.message'].with_user(SUPERUSER_ID).with_company(self._other_company())
        self._refuses(elsewhere.send, CUSTOMER, 'From the other company', outgoing_callerid=LINE, whatsapp=False)
        elsewhere.send(CUSTOMER, 'From the other company', outgoing_callerid=OTHER_LINE, whatsapp=False)
        self.assertEqual([row['From'] for row in self.sent], [OTHER_LINE])

    def test_a_reply_by_hand_does_not_leave_by_whatsapp(self):
        sender = self.env['connect.whatsapp_sender'].sudo().create({
            'number': LINE, 'status': 'ONLINE', 'sid': key('XE'), 'twilio_account_sid': self.account})
        self._text('Hello', prefix='whatsapp:')
        self._text('STOP')
        self._refuses(self._compose)
        sender.with_user(self.reader).send_whatsapp(CUSTOMER, 'WhatsApp was chosen')
        self.assertEqual([row['To'] for row in self.sent], ['whatsapp:' + CUSTOMER])
