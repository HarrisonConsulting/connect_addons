# -*- coding: utf-8 -*-
import re
from unittest.mock import MagicMock, patch

from odoo.addons.connect.system_parameters import set_system_param
from odoo.exceptions import ValidationError
from odoo.tests import tagged

from .common import TwilioTestCommon


@tagged('at_install', '-post_install')
class TestWhatsappOriginate(TwilioTestCommon):
    """A WhatsApp click-to-call still rings the agent over ordinary voice.

    Only the TwiML that leg executes speaks WhatsApp. Putting the
    "whatsapp:" identity on the outer call's From made Twilio accept the
    create, report From=None and end the call as busy in the same second,
    so the <WhatsApp> verb never ran.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Configure a locally usable WhatsApp voice path; all provider clients
        # remain fixtures. Explicit routing keeps multiple installed adapters
        # from guessing the caller's selected service.
        cls.application = cls.env['connect.twilio.twiml'].with_context(install_mode=True).create({
            'name': 'WhatsApp voice test', 'sid': 'AP' + '1' * 32,
        })
        with patch.object(type(cls.env['connect.settings']), 'get_client', return_value=None):
            cls.domain = cls.env['connect.twilio.domain'].with_context(no_twilio_create=True).create({
                'friendly_name': 'WhatsApp voice test', 'subdomain': 'whatsappvoice',
            })
        cls.pbx_user = cls._create_connect_user(
            'wa_caller', originate_provider='twilio', username='wacaller',
            domain=cls.domain.id, client_enabled=True)
        cls.caller = cls.pbx_user.user
        cls.pbx_user.whatsapp_sender_id = cls.env['connect.whatsapp_sender'].sudo().create({
            'number': '+19990001111', 'status': 'ONLINE', 'sid': 'XE' + '1' * 32,
            'voice_application': cls.application.id})
        cls.voice_id = cls.env['connect.twilio.outgoing_callerid'].create({
            'friendly_name': 'Voice', 'number': '+12025550180', 'callerid_type': 'number',
            'twilio_account_sid': 'ACtest', 'is_default': True})
        cls.settings = cls.env['connect.settings'].sudo()

        set_system_param(cls.env, 'connect.api_url', 'https://pbx.example.com/')
        cls.settings.invalidate_model(['api_url'])
        cls.settings.set_param('account_sid', 'ACtest')
        cls.grant = cls.env['connect.twilio.whatsapp.permission'].create({
            'account_sid': 'ACtest', 'sender': '+19990001111', 'recipient': '+37360681783',
            'decision': 'accepted', 'message_sid': 'SMtest', 'sender_sid': 'XE' + '1' * 32,
        })

    def test_denied_or_unrelated_permission_blocks_the_agent_leg(self):
        with self.assertRaises(ValidationError):
            self._originate('+12025550129', True)
        self.grant.decision = 'rejected'
        with self.assertRaises(ValidationError):
            self._originate('+37360681783', True)

    def _originate(self, number, whatsapp_call):
        """Run originate_call against a fake Twilio client, return its kwargs."""
        captured = {}
        fake = MagicMock()

        def create(**kwargs):
            captured.update(kwargs)
            result = MagicMock()
            result.sid = 'CA' + '1' * 32
            result.account_sid = 'ACtest'
            return result

        fake.calls.create.side_effect = create
        with patch.object(type(self.settings), 'get_client', return_value=fake):
            self.settings.with_user(self.caller).originate_call(
                number, whatsapp_call=whatsapp_call)
        return captured

    def test_whatsapp_leg_keeps_a_voice_caller_id(self):
        kwargs = self._originate('+37360681783', True)
        self.assertEqual(kwargs['from_'], self.voice_id.number)
        self.assertFalse(
            str(kwargs['from_']).startswith('whatsapp:'),
            'the voice leg to the agent must not carry a whatsapp: From')

    def test_whatsapp_identity_stays_in_the_twiml(self):
        kwargs = self._originate('+37360681783', True)
        self.assertIn('<WhatsApp', kwargs['twiml'])
        caller_id = re.search(r'callerId="([^"]+)"', kwargs['twiml'])
        self.assertTrue(caller_id)
        self.assertTrue(
            caller_id.group(1).startswith('whatsapp:'),
            'the WhatsApp identity belongs on the inner <Dial callerId>')

    def test_plain_voice_call_is_unaffected(self):
        kwargs = self._originate('+37360681783', False)
        self.assertFalse(str(kwargs['from_']).startswith('whatsapp:'))
        self.assertNotIn('<WhatsApp', kwargs['twiml'])
        self.assertEqual(kwargs['from_'], self.voice_id.number)

    def test_foreign_voice_id_cannot_start_a_phone_call(self):
        self.voice_id.twilio_account_sid = 'ACother'
        fake = MagicMock()
        with patch.object(type(self.settings), 'get_client', return_value=fake), self.assertRaises(ValidationError):
            self.settings.with_user(self.caller).originate_call('+12025550111')
        fake.calls.create.assert_not_called()

    # --- the ledger has to know it was WhatsApp ---
    # Nothing on the outer leg says so: its From is a plain voice caller
    # ID and its To is the agent's client: URI, so the status webhook
    # reports call_type 'phone'. Only originate_call knows, and the call
    # record takes its type from this first leg.

    def _originated_channel(self):
        return self.env['connect.channel'].sudo().search(
            [('sid', '=', 'CA' + '1' * 32)], limit=1)

    def test_originate_marks_the_leg_as_whatsapp(self):
        self._originate('+37360681783', True)
        self.assertEqual(self._originated_channel().call_type, 'whatsapp')

    def test_originate_marks_a_plain_call_as_phone(self):
        self._originate('+37360681783', False)
        self.assertEqual(self._originated_channel().call_type, 'phone')


@tagged('at_install', '-post_install')
class TestOriginateOrigin(TwilioTestCommon):
    """Click-to-call is answered only by the tab that placed it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.pbx_user = cls._create_connect_user(
            'origin_caller', originate_provider='twilio')
        cls.caller = cls.pbx_user.user
        cls.settings = cls.env['connect.settings'].sudo()
        cls.env['connect.twilio.outgoing_callerid'].create({
            'friendly_name': 'Voice', 'number': '+12025550180', 'callerid_type': 'number', 'is_default': True})

    def _to(self, **kwargs):
        account = 'AC' + '0' * 32
        self.settings.set_param('account_sid', account)
        self.settings.set_param('api_url', 'https://calls.example.org/')
        fake = MagicMock()
        fake.calls.create.return_value.configure_mock(sid='CA' + '2' * 32, account_sid=account)
        with patch.object(type(self.settings), 'get_client', return_value=fake):
            self.settings.with_user(self.caller).originate_call(
                '+37360681783', **kwargs)
        return fake.calls.create.call_args.kwargs['to']

    def test_origin_nonce_rides_on_the_client_leg(self):
        to = self._to(origin_nonce='tab-nonce-1')
        self.assertTrue(to.startswith('client:'))
        self.assertIn('&Origin=tab-nonce-1', to)

    def test_no_nonce_leaves_the_client_leg_unchanged(self):
        self.assertNotIn('Origin=', self._to())
