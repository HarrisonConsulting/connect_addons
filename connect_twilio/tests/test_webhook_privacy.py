# -*- coding: utf-8 -*-
"""Webhook handlers are not RPC endpoints, and the voicemail proxy only
fetches provider media.

The handlers trust their params because the controller checked the Twilio
signature first. Over /web/dataset/call_kw nothing checks it, so any
logged-in user (portal included) could forge a call event or plant a
voicemail URL the proxy would then fetch server-side.
"""
from odoo.exceptions import AccessError
from odoo.service.model import get_public_method
from odoo.tests import tagged

from .common import TwilioTestCommon

WEBHOOK_HANDLERS = [
    ('connect.call', 'on_call_action'),
    ('connect.call', 'on_call_status'),
    ('connect.call', 'on_vm_recording_status'),
    ('connect.channel', 'on_call_status'),
    ('connect.message', 'receive'),
    ('connect.recording', 'on_recording_status'),
    ('connect.recording', 'update_transcript'),
    ('connect.twilio.domain', 'route_call'),
    ('connect.twilio.number', 'route_call'),
    ('connect.twilio.number', 'render'),
    ('connect.twilio.exten', 'render'),
    ('connect.twilio.callflow', 'gather_action'),
    ('connect.twilio.callflow', 'on_call_action'),
    ('connect.twilio.callflow', 'render'),
    ('connect.twilio.twiml', 'render'),
    ('connect.twilio.outgoing_callerid', 'update_status'),
    ('connect.whatsapp_sender', 'update_message_status'),
    ('connect.user', 'on_call_action'),
    ('connect.user', 'render'),
    ('connect.task', 'on_carrier_event'),
    ('connect.task', 'accept_callback_offer'),
    ('connect.task', 'rejoin_by_pin'),
    ('connect.task', 'verify_pin_and_rejoin'),
    ('connect.queue', 'admit'),
    ('connect.queue', 'on_hold'),
    ('connect.queue', 'on_action'),
    ('connect.queue', 'render_wait_app'),
    ('connect.queue', 'render'),
    ('connect.callout', 'on_callout_status'),
    ('connect.callout', 'on_callout_action'),
    ('connect.callout', 'render'),
]


@tagged('at_install', '-post_install')
class TestWebhookHandlersArePrivate(TwilioTestCommon):

    def test_webhook_handlers_cannot_be_called_remotely(self):
        for model_name, method in WEBHOOK_HANDLERS:
            with self.subTest(model=model_name, method=method):
                with self.assertRaises(AccessError):
                    get_public_method(self.env[model_name], method)


@tagged('at_install', '-post_install')
class TestVoicemailMediaHost(TwilioTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.settings = cls.env['connect.settings'].sudo()

    def test_twilio_media_host_is_trusted(self):
        for url in (
            'https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/RE1',
            'https://media.twiliocdn.twilio.com/RE1',
        ):
            with self.subTest(url=url):
                self.assertTrue(self.settings._is_trusted_media_url(url))

    def test_other_media_hosts_are_refused(self):
        for url in (
            'https://evil.example/RE1',
            'https://api.twilio.com.evil.example/RE1',
            'https://eviltwilio.com/RE1',
            'http://api.twilio.com/2010-04-01/Recordings/RE1',
            'https://user:pw@api.twilio.com/2010-04-01/Recordings/RE1',
            'http://169.254.169.254/latest/meta-data/',
            'http://localhost:8069/web/database/list',
            '/web/content/1',
            '',
            False,
        ):
            with self.subTest(url=url):
                self.assertFalse(self.settings._is_trusted_media_url(url))

    def test_s3_bucket_is_trusted_only_when_s3_recordings_are_on(self):
        url = 'https://acme-rec.s3.us-east-1.amazonaws.com/RE1.wav'
        self.settings.set_param('s3_recordings_enabled', False)
        self.assertFalse(self.settings._is_trusted_media_url(url))
