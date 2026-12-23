# -*- coding: utf-8 -*-
"""Credentials used to fetch recording media through the Odoo proxy.

An unauthenticated fetch answers 403, the proxy turns that into an error
status, and the browser's audio element reports a 0-second recording — so
the credentials have to reach Twilio, and only Twilio.
"""
from odoo.exceptions import AccessError
from odoo.service.model import get_public_method
from odoo.tests import tagged

from .common import TwilioTestCommon

ACCOUNT_SID = 'ACmediatest'
AUTH_TOKEN = 'media_test_auth_token'


@tagged('at_install', '-post_install')
class TestRecordingMedia(TwilioTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The Settings screen stores the account in ir.config_parameter,
        # which wins over the connect.settings columns: a database with a
        # configured account would otherwise answer with its own.
        cls.icp = cls.env['ir.config_parameter'].sudo()
        cls.icp.set_param('connect_twilio.account_sid', ACCOUNT_SID)
        cls.icp.set_param('connect_twilio.auth_token', AUTH_TOKEN)
        cls.settings = cls.env['connect.settings'].sudo()

    def test_twilio_media_is_fetched_with_the_account_credentials(self):
        auth = self.settings._get_media_auth(
            'https://api.twilio.com/2010-04-01/Accounts/{}/Recordings/RE1'
            .format(ACCOUNT_SID))

        self.assertEqual(auth, (ACCOUNT_SID, AUTH_TOKEN))

    def test_external_storage_media_gets_no_twilio_credentials(self):
        """External Storage serves from a bucket: never send the auth token."""
        auth = self.settings._get_media_auth(
            'https://recordings.s3.eu-central-1.amazonaws.com/RE1')

        self.assertIsNone(auth)

    def test_a_lookalike_host_gets_no_credentials(self):
        auth = self.settings._get_media_auth(
            'https://api.twilio.com.evil.example/RE1')

        self.assertIsNone(auth)

    def test_no_credentials_configured_means_anonymous(self):
        self.icp.set_param('connect_twilio.auth_token', False)
        self.settings.set_param('auth_token', False)

        auth = self.settings._get_media_auth(
            'https://api.twilio.com/2010-04-01/Recordings/RE1')

        self.assertIsNone(auth)

    def test_media_credentials_need_the_superuser_environment(self):
        """A caller that forgets sudo gets nothing, and playback would be empty."""
        url = 'https://api.twilio.com/2010-04-01/Recordings/RE1'
        person = self.env['connect.settings'].with_user(self.env.ref('base.user_admin'))

        self.assertIsNone(person._get_media_auth(url))

    def test_media_credentials_are_not_reachable_over_rpc(self):
        """call_kw only exposes public methods: the Twilio token must not be one."""
        with self.assertRaises(AccessError):
            get_public_method(self.env['connect.settings'], '_get_media_auth')
