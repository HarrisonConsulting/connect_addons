# -*- coding: utf-8 -*-
from unittest.mock import patch

from odoo import Command
from odoo.tests import tagged
from twilio.twiml.voice_response import VoiceResponse

from .common import TwilioTestCommon

MARKER = str(VoiceResponse().pause(length=7))


@tagged('at_install', '-post_install')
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

    def _client(self):
        response = VoiceResponse()
        self.pbx_user.render_client(
            response, {'Caller': '+19789814066', 'CallSid': self.channel.sid}, {})
        return str(response)

    def _external(self):
        return str(self.domain.originate_external_call(
            '+15550006666',
            {'Caller': 'client:' + self.identity, 'CallSid': self.channel.sid}))

    def _ring_group(self):
        callflow = self.env['connect.twilio.callflow'].create({
            'name': 'Live media ring group',
            'ring_users': [Command.set([self.pbx_user.id])],
        })
        self.env['connect.twilio.user_callflow'].create({
            'user': self.pbx_user.id, 'callflow_type': 'client', 'prio': 1, 'method': 'render_client',
        })
        return str(callflow.render(
            request={'Caller': '+19789814066', 'CallSid': self.channel.sid}))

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

    def _assert_site(self, render, direction):
        plain = render()
        self.assertEqual(plain, self._without_hook(render))
        self.assertNotIn('Pause', plain)
        marked, seen = self._with_marker(render)
        self.assertEqual(seen, [(self.channel, direction)])
        self.assertEqual(marked, plain.replace('<Dial', MARKER + '<Dial', 1))
        self.assertLess(marked.index(MARKER), marked.index('<Dial'))

    def test_browser_client_dial_is_inbound(self):
        self._assert_site(self._client, 'inbound')

    def test_dialer_external_number_dial_is_outbound(self):
        self._assert_site(self._external, 'outbound')

    def test_ring_group_with_a_browser_client_is_inbound(self):
        self._assert_site(self._ring_group, 'inbound')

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
