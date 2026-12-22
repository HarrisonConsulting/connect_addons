# -*- coding: utf-8 -*-
"""VoiceTel contributes From lines only while it is the provider that sends."""
from types import SimpleNamespace
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged

from .common import VoiceTelTestCommon


@tagged('post_install', '-at_install')
class TestVoiceTelSmsFrom(VoiceTelTestCommon):

    def test_lines_are_listed_only_while_voicetel_sends(self):
        Number = self.env['connect.voicetel.number']
        Number.create({'phone_number': '+15552220001'})
        Number.create({'phone_number': '+15552220002', 'is_ignored': True})
        Settings = type(self.env['connect.settings'])
        composer = self.env['sms.composer']
        with patch.object(Settings, '_get_message_provider', return_value='voicetel'):
            listed = dict(composer._list_all_numbers())
        self.assertEqual(listed.get('+15552220001'), '+15552220001')
        self.assertNotIn('+15552220002', listed)
        with patch.object(Settings, '_get_message_provider', return_value='twilio'):
            listed = dict(composer._list_all_numbers())
        self.assertNotIn('+15552220001', listed)
        self.assertNotIn('+15552220002', listed)

    def test_default_from_is_the_users_voicetel_line(self):
        caller = self.env['connect.voicetel.outgoing_callerid'].create({
            'friendly_name': 'VoiceTel',
            'number': '+15552220003',
            'callerid_type': 'number',
        })
        connect_user = self._create_connect_user('smsfromvoicetel')
        connect_user.voicetel_outgoing_callerid = caller
        Settings = type(self.env['connect.settings'])
        composer = self.env['sms.composer'].with_user(connect_user.user)
        with patch.object(Settings, '_get_message_provider', return_value='voicetel'):
            self.assertEqual(composer._default_outgoing_callerid(), '+15552220003')
        with patch.object(Settings, '_get_message_provider', return_value='twilio'):
            self.assertNotEqual(composer._default_outgoing_callerid(), '+15552220003')

    def test_new_conversation_uses_voicetel_without_twilio_callerid(self):
        if 'connect.conversation_wizard' not in self.env:
            self.skipTest('Requires Connect PBX')
        caller = self.env['connect.voicetel.outgoing_callerid'].create({
            'friendly_name': 'SMS line', 'number': '+15552220004', 'callerid_type': 'number',
        })
        user = self._create_connect_user('newvoicetel')
        user.write({
            'voicetel_outgoing_callerid': caller.id, 'twilio_outgoing_callerid': False,
            'originate_provider': 'twilio', 'message_provider': 'voicetel',
        })
        wizard = self.env['connect.conversation_wizard'].with_user(user.user).create({
            'phone': '+13125550199',
        })
        self.assertEqual(wizard.phone_a, caller.number)
        action = wizard.action_start_conversation()
        conv = wizard.env['connect.conversation'].browse(action['res_id'])
        self.assertEqual((conv.phone_a, conv.phone_b), (caller.number, wizard.phone))
        self.assertEqual(conv.provider, 'voicetel')
        self.assertFalse(conv.partner_id)
        with patch.object(type(self.env['connect.message']), 'send') as send:
            conv.send_message('Test')
            send.assert_called_once_with(
                recipient=wizard.phone, body='Test', outgoing_callerid=caller.number,
                res_model=None, res_id=None)

    def test_a_refused_sms_names_the_provider_reason(self):
        def create(**kwargs):
            error = Exception('transport')
            error.msg = 'VoiceML refused the From number +15552220009'
            raise error

        client = SimpleNamespace(messages=SimpleNamespace(create=create))
        Settings = type(self.env['connect.settings'])
        with patch.object(Settings, 'get_voicetel_client', return_value=client), \
                patch.object(Settings, 'voicetel_webhook_url', return_value='https://test.example.com/hook'):
            with self.assertRaises(ValidationError) as caught:
                self.env['connect.message'].voicetel_client_send(
                    '+12705550163', '+15552220009', 'Did you get this message?')
        self.assertIn('VoiceML refused the From number', str(caught.exception))
        self.assertNotIn('Contact admin', str(caught.exception))
