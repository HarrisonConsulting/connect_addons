# -*- coding: utf-8 -*-
"""A person's Twilio phone: SIP address, browser token, dial plan and ring order."""

from twilio.twiml.voice_response import VoiceResponse

from odoo import Command
from odoo.exceptions import ValidationError
from odoo.tests import tagged

from .common import TwilioTestCommon

API_KEY = 'SK' + '1' * 32
ACCOUNT = 'AC' + '1' * 32


class TwilioUserCommon(TwilioTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.application = cls.env['connect.twilio.twiml'].with_context(install_mode=True).create({
            'name': 'Phone app', 'sid': 'AP' + '7' * 32, 'code_type': 'twiml', 'twiml': '<Response/>'})
        cls.domain = cls.env['connect.twilio.domain'].create({
            'friendly_name': 'Phones', 'subdomain': 'phonetest', 'application': cls.application.id})

    @classmethod
    def _phone_user(cls, username, **values):
        return cls._create_connect_user('login-' + username, username=username, domain=cls.domain.id, **values)


@tagged('post_install', '-at_install')
class TestTwilioUsername(TwilioUserCommon):

    def test_username_must_be_alphanumeric(self):
        with self.assertRaises(ValidationError) as error:
            self._phone_user('bad-user!')
        self.assertIn('alphanumeric', str(error.exception))

    def test_username_cannot_be_changed(self):
        user = self._phone_user('keepname')
        with self.assertRaises(ValidationError) as error:
            user.write({'username': 'newname'})
        self.assertIn('cannot be changed', str(error.exception))
        self.assertEqual(user.username, 'keepname')

    def test_sip_address_follows_the_edge(self):
        """The roaming edge is the global address; any other edge names itself in it."""
        user = self._phone_user('jdoe', twilio_edge='roaming')
        self.assertEqual(user.uri, 'jdoe@phonetest.sip.twilio.com')
        self.assertEqual(user.connect_uri, 'jdoe@phonetest.sip.twilio.com')
        user.twilio_edge = 'ashburn'
        self.assertEqual(user.uri, 'jdoe@phonetest.sip.twilio.com')
        self.assertEqual(user.connect_uri, 'jdoe@phonetest.sip.ashburn.twilio.com')

    def test_a_person_is_found_by_sip_and_client_address(self):
        user = self._phone_user('lookup')
        users = self.env['connect.user']
        self.assertEqual(users.get_user_by_uri('sip:lookup@phonetest.sip.twilio.com'), user)
        self.assertEqual(users.get_user_by_uri('client:' + user.get_client_identity()), user)

    def test_an_unknown_or_unreadable_address_finds_nobody(self):
        self._phone_user('lookup')
        for address in ('sip:nobody@phonetest.sip.twilio.com', 'garbage', '', None, False):
            with self.subTest(address=address):
                self.assertFalse(self.env['connect.user'].get_user_by_uri(address))

    def test_a_generated_password_meets_the_twilio_rule(self):
        passwords = {self.env['connect.user'].generate_twilio_password() for _attempt in range(20)}
        self.assertEqual(len(passwords), 20)
        for password in passwords:
            self.assertGreaterEqual(len(password), 12)
            self.assertTrue(any(char.islower() for char in password))
            self.assertTrue(any(char.isupper() for char in password))
            self.assertTrue(any(char.isdigit() for char in password))


@tagged('post_install', '-at_install')
class TestTwilioClientToken(TwilioUserCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.phone_user = cls._phone_user('tokenuser', client_enabled=True, originate_provider='twilio')
        cls.phone_user.user.group_ids = [Command.link(cls.env.ref('connect.group_user').id)]
        cls._credentials(ACCOUNT, API_KEY, 'not-a-real-secret')

    @classmethod
    def _credentials(cls, account, key, secret):
        settings = cls.env['connect.settings'].sudo()
        cls.env['ir.config_parameter'].sudo().search([('key', 'in', [
            'connect_twilio.account_sid', 'connect_twilio.twilio_api_key',
            'connect_twilio.twilio_api_secret'])]).unlink()
        settings.search([], limit=1).write({
            'account_sid': account, 'twilio_api_key': key, 'twilio_api_secret': secret})

    def _token(self):
        return self.env['connect.user'].with_user(self.phone_user.user).get_client_token()

    def test_a_token_is_issued(self):
        result = self._token()
        self.assertNotIn('error', result)
        self.assertEqual(result['token'].count('.'), 2)

    def test_no_token_with_the_web_phone_off(self):
        self.phone_user.client_enabled = False
        self.assertEqual(self._token(), {'token': False})

    def test_no_token_and_no_error_without_an_api_key(self):
        """A neutralized copy has no key; signing without one raises."""
        self._credentials(ACCOUNT, False, False)
        self.assertEqual(self._token(), {'token': False})

    def test_no_token_for_someone_without_a_phone(self):
        user = self.phone_user.user
        self.phone_user.unlink()
        self.assertFalse(self.env['connect.user'].with_user(user).get_client_token().get('token'))


@tagged('post_install', '-at_install')
class TestTwilioUserDialPlan(TwilioUserCommon):

    def _flows(self, user):
        return self.env['connect.twilio.user_callflow'].search([('user', '=', user.id)], order='prio')

    def test_the_web_phone_rings_for_its_own_time(self):
        user = self._phone_user('webring', client_enabled=True, client_ring_timeout=25)
        response = VoiceResponse()
        user.render_client(response, {'Caller': '+12015550100'}, {})
        self.assertIn('<Client', str(response))
        self.assertIn('webring@phonetest.sip.twilio.com', str(response))
        self.assertIn('timeout="25"', str(response))

    def test_the_desk_phone_rings_for_its_own_time(self):
        user = self._phone_user('deskring', sip_enabled=True, sip_ring_timeout=35)
        response = VoiceResponse()
        user.render_sip(response, {'Caller': '+12015550100'}, {})
        self.assertIn('<Sip', str(response))
        self.assertIn('deskring@phonetest.sip.twilio.com', str(response))
        self.assertIn('timeout="35"', str(response))

    def test_each_enabled_device_gets_one_step(self):
        for field, kind in (('client_enabled', 'client'), ('sip_enabled', 'sip'), ('voicemail_enabled', 'voicemail')):
            with self.subTest(kind=kind):
                flow = self._flows(self._phone_user('step' + kind, **{field: True}))
                self.assertEqual(flow.mapped('callflow_type'), [kind])
                self.assertEqual(flow.method, 'render_' + kind)

    def test_turning_the_web_phone_off_removes_its_step(self):
        user = self._phone_user('stepoff', client_enabled=True)
        self.assertTrue(self._flows(user))
        user.client_enabled = False
        self.assertFalse(self._flows(user))

    def test_the_chosen_order_is_the_ring_order(self):
        """Voicemail always comes after the devices."""
        user = self._phone_user('steporder', client_enabled=True, client_priority='2',
                                sip_enabled=True, sip_priority='1', voicemail_enabled=True)
        self.assertEqual(self._flows(user).mapped('callflow_type'), ['sip', 'client', 'voicemail'])
