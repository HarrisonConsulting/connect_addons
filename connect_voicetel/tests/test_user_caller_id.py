# -*- coding: utf-8 -*-
"""Caller ID presented for calls a VoiceTel PBX user places.

An empty caller ID is not neutral: the platform replaces it with a number of
its own, which then shows on the callee's phone and lands in the ledger as a
bogus caller.
"""
from unittest.mock import patch

from odoo.tests import tagged
from odoo.exceptions import UserError
from odoo.addons.connect_voicetel.models.voiceml_response import VoiceResponse

from .common import VoiceTelTestCommon


@tagged('at_install', '-post_install')
class TestUserCallerId(VoiceTelTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['ir.config_parameter'].sudo().set_param(
            'connect.api_url', 'https://odoo.test/')
        cls.env['ir.config_parameter'].sudo().set_param(
            'web.base.url', 'https://odoo.test/')
        Settings = type(cls.env['connect.settings'])
        with patch.object(Settings, 'get_voicetel_client', return_value=None):
            cls.domain = cls.env['connect.voicetel.domain'].with_context(
                no_voicetel_create=True).create({
                    'friendly_name': 'callerid-test',
                    'subdomain': 'calleridtest',
                })
        cls.pbx_user = cls._create_connect_user(
            'calleriduser', voicetel_username='calleriduser',
            voicetel_domain=cls.domain.id, voicetel_sip_enabled=True)
        cls.uri = cls.pbx_user.voicetel_uri
        taken = set(
            cls.env['connect.voicetel.exten'].search([]).mapped('number'))
        cls.number = next(
            str(n) for n in range(7100, 8000) if str(n) not in taken)
        cls.env['connect.voicetel.outgoing_callerid'].search(
            [('is_default', '=', True)]).is_default = False

    def _default_callerid(self, number='+15550009999'):
        # callerid_type 'number' is an owned number: no validation step, so
        # it may be the default straight away.
        return self.env['connect.voicetel.outgoing_callerid'].create({
            'friendly_name': 'Default',
            'number': number,
            'callerid_type': 'number',
            'is_default': True,
        })

    def test_sip_uri_is_built_from_label_and_suffix(self):
        self.assertEqual(self.domain.domain_name, 'calleridtest.vml.voice.tel')
        self.assertEqual(self.uri, 'calleriduser@calleridtest.vml.voice.tel')
        self.assertEqual(
            self.domain.wss_url, 'wss://calleridtest.vml.voice.tel:8443')

    def test_extension_is_the_caller_id(self):
        self._default_callerid()
        self.env['connect.voicetel.exten'].create({
            'number': self.number,
            'dst': 'connect.user,{}'.format(self.pbx_user.id),
        })

        self.assertEqual(self.pbx_user.voicetel_caller_id(), self.number)

    def test_without_extension_falls_back_to_the_default_callerid(self):
        default = self._default_callerid()

        self.assertEqual(self.pbx_user.voicetel_caller_id(), default.number)

    def test_own_outgoing_callerid_wins_over_the_default(self):
        self._default_callerid()
        own = self.env['connect.voicetel.outgoing_callerid'].create({
            'friendly_name': 'Own',
            'number': '+15550008888',
            'callerid_type': 'number',
        })
        self.pbx_user.voicetel_outgoing_callerid = own

        self.assertEqual(self.pbx_user.voicetel_caller_id(), own.number)

    def test_last_resort_is_the_sip_username(self):
        """With no number to present, the caller is still not anonymous."""
        self.assertEqual(
            self.pbx_user.voicetel_caller_id(), self.pbx_user.voicetel_username)

    def test_dialplan_caller_id_resolves_the_calling_user(self):
        """_voicetel_get_caller_id maps the calling SIP URI to its caller ID."""
        self._default_callerid()
        self.env['connect.voicetel.exten'].create({
            'number': self.number,
            'dst': 'connect.user,{}'.format(self.pbx_user.id),
        })

        caller_id = self.env['connect.user']._voicetel_get_caller_id(
            {'Caller': 'sip:{}'.format(self.uri)}, {})

        self.assertEqual(caller_id, self.number)

    def test_a_user_on_another_domain_is_not_matched(self):
        """Same username, foreign host: left to the other provider."""
        user = self.env['connect.user'].get_user_by_uri(
            'sip:calleriduser@other.sip.example.com')

        self.assertNotEqual(user, self.pbx_user)

    def test_outside_caller_is_not_the_dial_caller_id(self):
        """VoiceTel drops a <Dial> whose callerId the account does not own."""
        caller_id = self.env['connect.user']._voicetel_get_caller_id(
            {'Caller': '+19785550166'}, {})

        self.assertIsNone(caller_id)

    def test_owned_number_calling_in_is_kept(self):
        self.env['connect.voicetel.number'].create(
            {'phone_number': '+15745550149'})

        caller_id = self.env['connect.user']._voicetel_get_caller_id(
            {'Caller': '+15745550149'}, {})

        self.assertEqual(caller_id, '+15745550149')

    def test_validated_outgoing_callerid_is_owned(self):
        self.env['connect.voicetel.outgoing_callerid'].create({
            'friendly_name': 'Validated', 'number': '+15550007777',
            'status': 'validated'})
        self.env['connect.voicetel.outgoing_callerid'].create({
            'friendly_name': 'Pending', 'number': '+15550006666'})
        User = self.env['connect.user']

        self.assertEqual(
            User._voicetel_owned_caller_id('+15550007777'), '+15550007777')
        self.assertIsNone(User._voicetel_owned_caller_id('+15550006666'))

    def test_outside_caller_rings_the_user_without_caller_id(self):
        response = VoiceResponse()
        self.pbx_user.voicetel_render_sip(response, {'Caller': '+19785550166'}, {})
        dialplan = str(response)

        self.assertIn('sip:{}'.format(self.uri), dialplan)
        self.assertNotIn('callerId', dialplan)

    def test_user_ring_dial_answers_on_bridge(self):
        response = VoiceResponse()
        self.pbx_user.voicetel_render_sip(response, {'Caller': '+19785550166'}, {})
        self.assertIn('answerOnBridge="true"', str(response))

    def test_owned_caller_keeps_caller_id_with_recording(self):
        self.env['connect.voicetel.number'].create(
            {'phone_number': '+15745550149'})
        Settings = type(self.env['connect.settings'])
        with patch.object(Settings, 'calls_are_recorded', return_value=True):
            response = VoiceResponse()
            self.pbx_user.voicetel_render_sip(
                response, {'Caller': '+15745550149'}, {})
        dialplan = str(response)

        self.assertIn('callerId="+15745550149"', dialplan)
        self.assertIn('record="record-from-answer-dual"', dialplan)

    def test_internal_caller_dials_with_their_caller_id(self):
        self.env['connect.voicetel.exten'].create({
            'number': self.number,
            'dst': 'connect.user,{}'.format(self.pbx_user.id),
        })
        callee = self._create_connect_user(
            'calleridcallee', voicetel_username='calleridcallee',
            voicetel_domain=self.domain.id, voicetel_sip_enabled=True)
        response = VoiceResponse()
        callee.voicetel_render_sip(
            response, {'Caller': 'sip:{}'.format(self.uri)}, {})

        self.assertIn('callerId="{}"'.format(self.number), str(response))

    def test_ring_group_omits_an_outside_caller_id(self):
        callflow = self.env['connect.voicetel.callflow'].create({
            'name': 'Ring group', 'ring_users': [(6, 0, [self.pbx_user.id])]})

        outside = str(callflow.render(request={'Caller': '+19785550166'}))
        self.env['connect.voicetel.number'].create(
            {'phone_number': '+15745550149'})
        owned = str(callflow.render(request={'Caller': '+15745550149'}))

        self.assertIn('<Dial', outside)
        self.assertNotIn('callerId', outside)
        self.assertIn('callerId="+15745550149"', owned)

    def test_user_leg_is_one_sip_noun_on_the_tenant_domain(self):
        """Browser and desk phones share the credential: one <Sip> rings all."""
        response = VoiceResponse()
        self.pbx_user.voicetel_render_sip(response, {'Caller': '+19785550166'}, {})
        dialplan = str(response)

        self.assertIn('<Sip', dialplan)
        self.assertIn('sip:{}'.format(self.uri), dialplan)
        self.assertNotIn('<Client', dialplan)
        self.assertNotIn('callerId', dialplan)
        self.assertIn(
            'https://odoo.test/voicetel/webhook/connect.user/call_action/{}'.format(
                self.pbx_user.id),
            dialplan)
        self.assertNotIn('#e=', dialplan)

    def test_enabling_sip_registers_the_sip_callflow(self):
        flows = self.env['connect.voicetel.user_callflow'].search(
            [('user', '=', self.pbx_user.id)])

        self.assertEqual(flows.mapped('callflow_type'), ['sip'])
        self.assertEqual(flows.method, 'voicetel_render_sip')

    def test_server_originate_refuses_attached_extension_before_client_or_history(self):
        settings = self.env['connect.settings'].with_user(self.pbx_user.user)
        Channel = self.env['connect.channel']
        before = Channel.search_count([])
        with patch.object(type(settings), '_get_originate_provider', return_value='voicetel'), \
                patch.object(type(settings), 'get_voicetel_client') as client:
            with self.assertRaisesRegex(UserError, 'in-call keypad'):
                settings.originate_call('+12025550123x123')
        client.assert_not_called()
        self.assertEqual(Channel.search_count([]), before)

    def test_browser_callback_refuses_attached_extension_without_destination_dial(self):
        result = str(self.domain.originate_external_call(
            '+12025550123x123', {'Caller': 'sip:unqualified@example.invalid'}))
        self.assertIn('in-call keypad', result)
        self.assertNotIn('<Dial', result)
        self.assertNotIn('<Number', result)
