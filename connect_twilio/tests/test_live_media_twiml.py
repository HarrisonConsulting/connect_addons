# -*- coding: utf-8 -*-
import re
from unittest.mock import patch

from odoo import Command
from odoo.tests import tagged
from twilio.twiml.voice_response import VoiceResponse

from .common import TwilioTestCommon

MARKER = '<Pause length="7" />'


@tagged('post_install', '-at_install')
class TestLiveMediaTwiml(TwilioTestCommon):
    """Every human-call render site the dialer's browser client takes part in
    offers its response to `connect.channel._live_media_twiml`, immediately
    before the `<Dial>`, and renders unchanged when nothing overrides it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with patch.object(type(cls.env['connect.settings']), 'get_client', return_value=None):
            cls.domain = cls.env['connect.twilio.domain'].with_context(
                no_twilio_create=True).create({
                    'friendly_name': 'live-media-test',
                    'subdomain': 'livemediatest',
                })
        cls.pbx_user = cls._create_connect_user(
            'livemediauser', username='livemediauser', domain=cls.domain.id,
            client_enabled=True)
        cls.identity = cls.pbx_user.get_client_identity()
        cls.env['connect.twilio.outgoing_callerid'].search(
            [('is_default', '=', True)]).is_default = False
        cls.env['connect.twilio.outgoing_callerid'].create({
            'friendly_name': 'Default',
            'number': '+15550009999',
            'callerid_type': 'number',
            'is_default': True,
        })
        cls.channel = cls.env['connect.channel'].create({
            'sid': 'CAlivemedia0001',
            'call': cls.env['connect.call'].create({}).id,
        })
        cls.env['connect.channel'].create({'caller': 'a sid-less leg'})

    def _client(self, caller='+12025550147'):
        response = VoiceResponse()
        self.pbx_user.render_client(
            response, {'Caller': caller, 'CallSid': self.channel.sid}, {})
        return str(response)

    def _external(self):
        return str(self.domain.originate_external_call(
            '+15550006666',
            {'Caller': 'client:' + self.identity, 'CallSid': self.channel.sid}))

    def _whatsapp(self, caller='client:'):
        sender = type('Sender', (), {'number': '+15550007777'})()
        with patch.object(type(self.env['connect.user']), '_get_usable_whatsapp_sender',
                          lambda *args, **kwargs: sender):
            return str(self.domain.originate_whatsapp_call(
                '+15550006666',
                {'Caller': caller + self.identity, 'CallSid': self.channel.sid}))

    def _ring_group(self):
        if not getattr(self, '_callflow', None):
            self._callflow = self.env['connect.twilio.callflow'].create({
                'name': 'Live media ring group',
                'ring_users': [Command.set([self.pbx_user.id])],
            })
            self.env['connect.twilio.user_callflow'].create({
                'user': self.pbx_user.id, 'callflow_type': 'client', 'prio': 1, 'method': 'render_client',
            })
        return str(self._callflow.render(
            request={'Caller': '+12025550147', 'CallSid': self.channel.sid}))

    def _with_marker(self, render):
        seen = []

        def hook(channel, response, direction):
            seen.append((channel, direction))
            response.pause(length=7)

        with patch.object(type(self.env['connect.channel']), '_live_media_twiml', hook):
            return render(), seen

    def _without_hook(self, render):
        with patch.object(type(self.env['connect.channel']), '_twilio_live_media',
                          lambda *args, **kwargs: None):
            return render()

    def _assert_site(self, render, direction, verbs):
        plain = render()
        self.assertEqual(plain, self._without_hook(render))
        self.assertNotIn('Pause', plain)
        self.assertEqual(re.findall(r'<(Dial|Start|Pause|Say)\b', plain), verbs)
        marked, seen = self._with_marker(render)
        self.assertEqual(seen, [(self.channel, direction)])
        self.assertEqual(marked, plain.replace('<Dial', MARKER + '<Dial', 1))
        self.assertLess(marked.index(MARKER), marked.index('<Dial'))

    def test_browser_client_dial_is_inbound(self):
        with patch.object(type(self.env['connect.settings']), 'calls_are_recorded', return_value=True):
            self._assert_site(self._client, 'inbound', ['Dial'])

    def test_extension_caller_does_not_start_inbound_media(self):
        xml, seen = self._with_marker(lambda: self._client('client:' + self.identity))
        self.assertIn('<Dial', xml)
        self.assertEqual(seen, [])

    def test_unrecorded_client_and_group_do_not_offer_media(self):
        with patch.object(type(self.env['connect.settings']), 'calls_are_recorded', return_value=False):
            for render in (self._client, self._ring_group):
                xml, seen = self._with_marker(render)
                self.assertIn('<Dial', xml)
                self.assertEqual(seen, [])

    def test_dialer_external_number_dial_is_outbound(self):
        self._assert_site(self._external, 'outbound', ['Dial'])

    def test_ring_group_with_a_browser_client_is_inbound(self):
        with patch.object(type(self.env['connect.settings']), 'calls_are_recorded', return_value=True):
            self._assert_site(self._ring_group, 'inbound', ['Say', 'Dial'])

    def test_mixed_group_waits_for_a_proven_browser_endpoint(self):
        self._ring_group()
        self.env['connect.twilio.user_callflow'].create({
            'user': self.pbx_user.id, 'callflow_type': 'sip', 'prio': 2, 'method': 'render_sip',
        })
        with patch.object(type(self.env['connect.settings']), 'calls_are_recorded', return_value=True):
            xml, seen = self._with_marker(self._ring_group)
        self.assertIn('<Sip', xml)
        self.assertIn('<Client', xml)
        self.assertEqual(seen, [])

    def test_whatsapp_dial_is_outbound(self):
        self._assert_site(self._whatsapp, 'outbound', ['Dial'])

    def test_sip_desk_phone_and_forwarded_legs_are_left_out(self):
        sip = lambda: self._whatsapp(caller='sip:')
        marked, seen = self._with_marker(sip)
        self.assertEqual(seen, [])
        self.assertNotIn('Pause', marked)
        request = {'Caller': 'client:' + self.identity, 'CallSid': self.channel.sid,
                   'forward_to': '+15550006666'}
        marked, seen = self._with_marker(
            lambda: str(self.domain.originate_external_call('+15550006666', request)))
        self.assertEqual(seen, [])
        self.assertNotIn('Pause', marked)
        forwarded = VoiceResponse()
        self.env['connect.channel']._twilio_live_media(forwarded, request, 'outbound')
        self.assertEqual(str(forwarded), str(VoiceResponse()))

    def test_a_response_that_already_streams_is_left_alone(self):
        seen = []

        def hook(channel, response, direction):
            seen.append(direction)
            response.start()

        with patch.object(type(self.env['connect.channel']), '_live_media_twiml', hook):
            response = VoiceResponse()
            request = {'CallSid': self.channel.sid}
            self.env['connect.channel']._twilio_live_media(response, request, 'inbound')
            self.env['connect.channel']._twilio_live_media(response, request, 'inbound')
        self.assertEqual(seen, ['inbound'])
        self.assertEqual(str(response).count('<Start'), 1)

    def test_debug_output_hides_stream_tickets(self):
        logged = []

        def hook(channel, response, direction):
            start = response.start()
            stream = start.stream(url='wss://tap.example/v1/tap/twilio')
            stream.parameter(name='ticket', value='SECRET-TICKET')
            stream.parameter(name='issuer', value='SECRET-ISSUER')

        with patch.object(type(self.env['connect.channel']), '_live_media_twiml', hook), \
                patch('odoo.addons.connect_twilio.models.domain.debug',
                      lambda rec, message, level='info': logged.append(message)):
            self._external()
        text = '\n'.join(logged)
        self.assertIn('Originate external', text)
        self.assertIn('[redacted]', text)
        self.assertNotIn('SECRET-TICKET', text)
        self.assertNotIn('SECRET-ISSUER', text)

    def test_default_hook_adds_nothing(self):
        response = VoiceResponse()
        self.assertIsNone(self.channel._live_media_twiml(response, 'inbound'))
        self.assertEqual(str(response), str(VoiceResponse()))

    def test_leg_without_a_sid_gets_an_empty_channel(self):
        seen = []

        def hook(channel, response, direction):
            seen.append(channel)

        with patch.object(type(self.env['connect.channel']), '_live_media_twiml', hook):
            self.env['connect.channel']._twilio_live_media(VoiceResponse(), {}, 'inbound')
            self.env['connect.channel']._twilio_live_media(
                VoiceResponse(), {'CallSid': 'CAunknown'}, 'inbound')
        self.assertEqual([len(c) for c in seen], [0, 0])
