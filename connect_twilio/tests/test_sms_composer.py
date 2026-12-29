# -*- coding: utf-8 -*-
"""Twilio contributes From lines only while it is the provider that sends."""
import json
from types import SimpleNamespace
from unittest.mock import patch

from odoo.exceptions import UserError, ValidationError
from odoo.tests import tagged
from twilio.http.response import Response
from twilio.rest import Client

from .common import TwilioTestCommon


@tagged('post_install', '-at_install')
class TestTwilioSmsFrom(TwilioTestCommon):

    def test_lines_are_listed_only_while_twilio_sends(self):
        Number = self.env['connect.twilio.number']
        Number.create({'phone_number': '+15551110001'})
        Number.create({'phone_number': '+15551110002', 'is_ignored': True})
        Settings = type(self.env['connect.settings'])
        composer = self.env['sms.composer']
        with patch.object(Settings, '_get_message_provider', return_value='twilio'):
            listed = dict(composer._list_all_numbers())
        self.assertEqual(listed.get('+15551110001'), '+15551110001')
        self.assertNotIn('+15551110002', listed)
        with patch.object(Settings, '_get_message_provider', return_value='voicetel'):
            listed = dict(composer._list_all_numbers())
        self.assertNotIn('+15551110001', listed)
        self.assertNotIn('+15551110002', listed)

    def test_default_from_is_the_users_twilio_line(self):
        caller = self.env['connect.twilio.outgoing_callerid'].create({
            'friendly_name': 'Main',
            'number': '+15551110003',
            'callerid_type': 'number',
        })
        connect_user = self._create_connect_user('smsfromtwilio')
        connect_user.twilio_outgoing_callerid = caller
        Settings = type(self.env['connect.settings'])
        composer = self.env['sms.composer'].with_user(connect_user.user)
        with patch.object(Settings, '_get_message_provider', return_value='twilio'):
            self.assertEqual(composer._default_outgoing_callerid(), '+15551110003')
        with patch.object(Settings, '_get_message_provider', return_value='voicetel'):
            self.assertNotEqual(composer._default_outgoing_callerid(), '+15551110003')

    def test_a_refused_sms_names_the_provider_reason(self):
        def create(**kwargs):
            error = Exception('transport')
            error.msg = (
                "Unable to create record: 'From' +15745550149 is not a "
                "Twilio phone number or Short Code country mismatch")
            raise error

        client = SimpleNamespace(messages=SimpleNamespace(create=create))
        Settings = type(self.env['connect.settings'])
        with patch.object(Settings, 'get_client', return_value=client):
            with self.assertRaises(ValidationError) as caught:
                self.env['connect.message'].client_send(
                    '+12705550163', '+15745550149', 'Did you get this message?')
        self.assertIn('+15745550149 is not a Twilio phone number', str(caught.exception))
        self.assertNotIn('Contact admin', str(caught.exception))

    def test_a_provider_error_code_names_the_reason(self):
        def create(**kwargs):
            return SimpleNamespace(
                error_code=21606,
                error_message='The From phone number is not a Twilio number',
            )

        client = SimpleNamespace(messages=SimpleNamespace(create=create))
        Settings = type(self.env['connect.settings'])
        with patch.object(Settings, 'get_client', return_value=client):
            with self.assertRaisesRegex(ValidationError, 'not a Twilio number'):
                self.env['connect.message'].client_send('+12705550163', '+15745550138', 'hi')

    def test_whatsapp_refusal_leaves_sms_to_be_tried(self):
        def create(**kwargs):
            raise Exception('no whatsapp sender')

        client = SimpleNamespace(messages=SimpleNamespace(create=create))
        Settings = type(self.env['connect.settings'])
        with patch.object(Settings, 'get_client', return_value=client):
            sent = self.env['connect.message'].client_send(
                '+12705550163', '+15745550138', 'hi', whatsapp=True)
        self.assertFalse(sent)


@tagged('post_install', '-at_install')
class TestSmsComposerProviderChoice(TwilioTestCommon):
    """A person's own provider choice decides whether the composer sends."""

    def setUp(self):
        super().setUp()
        self.account = 'AC' + '4' * 32
        settings = self.env['connect.settings'].sudo()
        settings.set_param('account_sid', self.account)
        settings.set_param('auth_token', 'fixture')
        self.line = self.env['connect.twilio.number'].create({'phone_number': '+15745550138'}).phone_number
        self.contact = self.env['res.partner'].create({
            'name': 'Provider choice', 'phone': '+12025550126', 'country_id': self.env.ref('base.us').id})
        client = Client(self.account, 'fixture')
        self.carrier = self.startPatcher(patch.object(client.http_client, 'request', side_effect=self._answer))
        self.startPatcher(patch.object(type(self.env['connect.settings']), 'get_client', return_value=client))

    def _answer(self, method, url, data=None, **kwargs):
        return Response(201, json.dumps({
            'sid': 'SM' + '4' * 32, 'account_sid': self.account, 'status': 'queued', 'num_media': '0',
            'to': data.get('To'), 'from': data.get('From'), 'body': data.get('Body')}))

    def _person(self, login, provider):
        person = self._create_connect_user(login, message_provider=provider)
        person.user.group_ids += self.env.ref('connect.group_user')
        return person.user

    def _compose(self, user):
        return self.env['sms.composer'].with_user(user).with_context(
            default_res_model='res.partner', default_res_id=self.contact.id,
            default_composition_mode='comment', default_number_field_name='phone',
        ).create({'body': 'hi from us', 'outgoing_callerid': self.line})

    def test_a_person_with_a_provider_sends_when_several_are_installed(self):
        user = self._person('composer-chosen', 'twilio')
        self._compose(user).action_send_sms()
        sent = self.env['connect.message'].sudo().search([('message_sid', '=', 'SM' + '4' * 32)])
        self.assertEqual((sent.sender_user, sent.partner, sent.from_number), (user, self.contact, self.line))

    def test_a_person_without_a_provider_is_told_to_choose_one(self):
        providers = self.env['connect.user']._fields['message_provider'].get_values(self.env)
        user = self._person('composer-unset', False)
        if len(providers) == 1:
            self._compose(user).action_send_sms()
            self.carrier.assert_called()
            return
        with self.assertRaisesRegex(UserError, 'Select a messaging provider'):
            self._compose(user).action_send_sms()
        self.carrier.assert_not_called()


@tagged('post_install', '-at_install')
class TestTwilioSmsComposer(TwilioTestCommon):

    def setUp(self):
        super().setUp()
        self.startPatcher(patch.object(type(self.env['connect.settings']), '_get_message_provider',
                                      return_value='twilio'))
        self.number = self.env['connect.twilio.number'].create({'phone_number': '+12025550125'})
        self.messages = self.env['connect.message']
        self.contact = self.env['res.partner'].create({
            'name': 'Composer test', 'phone': '+12025550126', 'country_id': self.env.ref('base.us').id,
        })

    def test_corrected_number_and_explicit_clear(self):
        wizard = self.env['sms.composer'].create({
            'res_model': 'res.partner', 'res_id': self.contact.id, 'number_field_name': 'phone',
            'composition_mode': 'comment', 'body': 'Test', 'outgoing_callerid': self.number.phone_number,
        })
        self.assertTrue(wizard.twilio_can_send_sms)
        self.assertIn(self.number.phone_number, dict(wizard._list_all_numbers()))
        if 'connect.telnyx.number' in self.env:
            other = self.env['connect.telnyx.number'].create({'phone_number': '+12025550127'})
            self.assertNotIn(other.phone_number, dict(wizard._list_all_numbers()))
            self.assertIn(other.phone_number, self.messages._owned_message_addresses())
        with patch.object(type(self.messages), 'send') as send:
            wizard.recipient_single_number_itf = '(202) 555-0128'
            wizard.action_send_sms()
            send.assert_called_once_with('+12025550128', 'Test', self.contact.id, 'res.partner',
                                         self.number.phone_number)
            wizard.recipient_single_number_itf = ''
            with self.assertRaises(UserError):
                wizard.action_send_sms()
            send.assert_called_once()
        self.assertEqual(self.contact.phone, '+12025550126')

    def test_retry_uses_the_original_sender_and_cannot_switch_an_identified_receipt(self):
        receipt = self.messages.create({'from_number': self.number.phone_number, 'status': 'failed',
                                        'account_sid': 'test-account', 'to_number': self.contact.phone,
                                        'body': 'Try again', 'sender_user': self.env.uid})
        self.assertEqual(receipt.direction, 'outgoing')
        settings = self.env['connect.settings'].sudo()
        with patch.object(type(self.messages), 'send') as send:
            settings.set_param('account_sid', 'different-account')
            with self.assertRaisesRegex(ValidationError, 'original Twilio account'):
                receipt.action_retry()
            send.assert_not_called()
            settings.set_param('account_sid', receipt.account_sid)
            receipt.action_retry()
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs['outgoing_callerid'], self.number.phone_number)
            with self.assertRaises(ValidationError):
                receipt._check_retry_provider('another')

    def test_public_actions_check_a_stale_draft_before_provider_dispatch(self):
        composer = self.env['sms.composer']
        values = {'composition_mode': 'comment', 'res_model': 'res.partner',
                  'res_id': self.contact.id, 'number_field_name': 'phone', 'body': 'Test'}
        draft = composer.create(values)
        self.assertTrue(draft.twilio_sms_expected)
        # Another provider can intercept the private method without super().
        with patch.object(type(self.env['connect.settings']), '_get_message_provider',
                          return_value='another'), patch.object(type(composer), '_action_send_sms') as dispatch:
            for submit in (draft.action_send_sms, draft.action_send_sms_mass_now):
                with self.assertRaisesRegex(ValidationError, 'Reopen the composer'):
                    submit()
            dispatch.assert_not_called()
            fresh = composer.create(values)
            self.assertFalse(fresh._has_twilio_draft())
            fresh.action_send_sms()
            dispatch.assert_called_once()

    def test_options_alone_protect_the_draft_without_a_route_digest(self):
        composer = self.env['sms.composer']
        item = self.env['ir.attachment'].create({'name': 'draft.txt', 'raw': b'x'})
        options = {
            'twilio_upload_ids': [(6, 0, [item.id])], 'twilio_feedback': True,
            'twilio_shorten_urls': True, 'twilio_send_at': '2031-02-01 14:30:00',
            'twilio_use_rcs': True, 'twilio_rcs_variables': '{}', 'twilio_rcs_content': 'revision',
            'twilio_rcs_backup': 'Text', 'twilio_rcs_expected': 'route',
            'twilio_smart_encoding': 'off', 'twilio_validity_period': 50, 'twilio_as_mms': True,
            'twilio_delivery_options': True, 'twilio_hide_text': True, 'twilio_mask_recipient': True,
        }
        with patch.object(type(self.env['connect.settings']), '_get_message_provider',
                          return_value='another'), patch.object(type(composer), '_action_send_sms') as dispatch:
            for key, value in options.items():
                with self.subTest(key=key):
                    values = {'body': 'Test', key: value, 'twilio_sms_expected': False}
                    # A rollback can discard unsaved records from the field cache.
                    with self.assertRaisesRegex(ValidationError, 'Reopen the composer'):
                        composer.new(values).action_send_sms()
                    with self.assertRaisesRegex(ValidationError, 'Reopen the composer'):
                        self.messages._check_composer_provider(composer.new(values), 'another')
            dispatch.assert_not_called()

    def test_ambiguous_provider_has_no_fallback_sender(self):
        with patch.object(type(self.env['connect.settings']), '_get_message_provider',
                          side_effect=UserError('Choose a provider.')):
            self.assertEqual(self.env['sms.composer']._list_all_numbers(), [])
            wizard = self.env['sms.composer'].create({'composition_mode': 'numbers', 'body': 'Test'})
            self.assertFalse(wizard.twilio_can_send_sms)
            with self.assertRaisesRegex(UserError, 'Choose a provider'):
                wizard.action_send_sms()
