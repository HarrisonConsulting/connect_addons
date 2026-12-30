"""An employee calls a customer over WhatsApp from the browser phone."""
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree

from twilio.request_validator import RequestValidator

from odoo.addons.connect.system_parameters import set_system_param
from odoo.tests import HttpCase, new_test_user, tagged

from .common import fixture_number

CUSTOMER = fixture_number(93)
SENDER = fixture_number(94)


@tagged('post_install', '-at_install')
class TestWhatsappDial(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.account, cls.token = 'AC' + uuid4().hex, uuid4().hex
        settings = cls.env['connect.settings'].sudo()
        for name, value in (('twilio_signature_mode', 'token'), ('twilio_auto_sync', False), ('twilio_region', 'us1'),
                            ('account_sid', cls.account), ('auth_token', cls.token), ('twilio_verify_requests', True),
                            ('twilio_browser_whatsapp', True)):
            settings.set_param(name, value)
        set_system_param(cls.env, 'connect.api_url', 'https://calls.example.org/')
        settings.invalidate_model(['api_url'])
        domain = cls.env['connect.twilio.domain'].with_context(no_twilio_create=True).create(
            {'friendly_name': 'whatsapp-dial', 'subdomain': 'whatsappdial'})
        login = new_test_user(cls.env, login='whatsapp-dial', groups='base.group_user,connect.group_user')
        cls.person = cls.env['connect.user'].with_context(no_clear_cache=True, no_twilio_create=True).create({
            'user': login.id, 'username': 'whatsappdial', 'domain': domain.id, 'sip_enabled': False,
            'client_enabled': True, 'originate_provider': 'twilio'})
        senders = cls.env['connect.whatsapp_sender']
        senders.search([]).write({'no_sync': True, 'is_default': False})
        application = cls.env['connect.twilio.twiml'].with_context(install_mode=True).create({
            'name': 'WhatsApp dial', 'sid': 'AP' + uuid4().hex})
        cls.sender = senders.create({
            'number': SENDER, 'sid': 'XE' + uuid4().hex, 'status': 'ONLINE', 'is_default': True,
            'voice_application': application.id})
        cls.permission = cls.env['connect.twilio.whatsapp.permission'].sudo().create({
            'account_sid': cls.account, 'sender': SENDER, 'recipient': CUSTOMER, 'message_sid': 'SM' + uuid4().hex,
            'sender_sid': cls.sender.sid, 'decision': 'accepted'})

    def _dial(self, target=None):
        """The markup Twilio receives when the browser phone places the call.

        The public route runs it as the Connect webhook user.
        """
        target = target or self.env['connect.twilio.domain'].with_user(
            self.person.user).prepare_whatsapp_call(CUSTOMER)
        self.call_sid = 'CA' + uuid4().hex
        caller = 'client:' + self.person.get_client_identity()
        form = {'AccountSid': self.account, 'CallSid': self.call_sid, 'CallStatus': 'ringing',
                'Direction': 'inbound', 'From': caller, 'Caller': caller, **target}
        url = self.base_url() + '/twilio/webhook/domain'
        signature = RequestValidator(self.token).compute_signature(url.replace('http:', 'https:'), form)
        answer = self.url_open(url, data=form, headers={'X-Twilio-Signature': signature})
        self.assertEqual(answer.status_code, 200)
        return ElementTree.fromstring(answer.text)

    def test_the_browser_phone_reaches_the_customer(self):
        for recorded in (False, True):
            with self.subTest(recorded=recorded), patch.object(
                    type(self.env['connect.settings']), 'calls_are_recorded', return_value=recorded):
                markup = self._dial()
                dial = markup.find('Dial')
                self.assertIsNotNone(dial, ElementTree.tostring(markup))
                self.assertEqual(dial.attrib['callerId'], 'whatsapp:' + SENDER)
                self.assertEqual(dial.find('WhatsApp').text, CUSTOMER)
                self.assertEqual('record' in dial.attrib, recorded)
                self.assertIn('/twilio/webhook/callaction', dial.attrib['action'],
                              'no action ends the employee leg when the customer leg moves')

    def test_the_call_is_offered_to_live_media(self):
        offered = []

        def hook(channel, response, direction):
            offered.append((channel.sid, direction, len(response.verbs)))
            response.pause(length=7)

        with patch.object(type(self.env['connect.channel']), '_live_media_twiml', hook):
            markup = self._dial()
        self.assertEqual(offered, [(self.call_sid, 'outbound', 0)])
        self.assertEqual([verb.tag for verb in markup], ['Pause', 'Dial'])

    def test_an_employee_without_a_browser_phone_cannot_call(self):
        target = self.env['connect.twilio.domain'].with_user(self.person.user).prepare_whatsapp_call(CUSTOMER)
        with self.env.cr.savepoint() as savepoint:
            self.person.with_context(no_twilio_create=True).client_enabled = False
            self.assertIsNone(self._dial(target).find('Dial'))
            savepoint.rollback()
            self.env.invalidate_all()
        with patch.object(type(self.env['connect.settings']), '_get_originate_provider', return_value='another'):
            self.assertIsNone(self._dial(target).find('Dial'))
        self.assertIsNotNone(self._dial(target).find('Dial'))

    def test_a_customer_who_withdrew_permission_is_not_called(self):
        target = self.env['connect.twilio.domain'].with_user(self.person.user).prepare_whatsapp_call(CUSTOMER)
        self.permission.decision = 'rejected'
        self.assertIsNone(self._dial(target).find('Dial'))
