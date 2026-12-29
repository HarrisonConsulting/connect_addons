# -*- coding: utf-8 -*-
"""Twilio contact-gate tests: the real SDK and the real gated client, with
only the carrier's HTTP replaced."""
import contextlib
import json
from unittest.mock import patch

from twilio.http.http_client import TwilioHttpClient
from twilio.http.response import Response

from odoo.addons.connect.system_parameters import set_system_param
from odoo.addons.connect.tests.common_contact import ContactCommon

from ..models.message import CARRIER_OPTOUT_PARAM
from .common import TwilioTestCommon

SID = 'AC' + '1' * 32
AUTH_TOKEN_PARAM = 'connect_twilio.auth_token'


class TwilioContactCommon(ContactCommon, TwilioTestCommon):
    """The auth token is answered by ``_twilio_param`` itself, so the tests
    run wherever secret parameters live outside the database."""

    def setUp(self):
        super().setUp()
        icp = self.env['ir.config_parameter'].sudo()
        # The SDK client reads the Twilio key and the inbound webhook reads
        # the Connect settings key; both carry the account.
        icp.set_param('connect_twilio.account_sid', SID)
        icp.set_param('connect.account_sid', SID)
        set_system_param(self.env, 'connect.api_url', 'https://gate.example.org/')
        self.env['connect.settings'].invalidate_model(['api_url'])
        settings = type(self.env['connect.settings'])
        twilio_param = settings._twilio_param

        def auth_token(settings_self, key, legacy):
            if key == AUTH_TOKEN_PARAM:
                return 'token'
            return twilio_param(settings_self, key, legacy)

        self.startPatcher(patch.object(settings, '_twilio_param', auth_token))
        self.sent = []

    def carrier_optout(self, state='on'):
        self.env['ir.config_parameter'].sudo().set_param(CARRIER_OPTOUT_PARAM, state)

    def line(self, number):
        return self.env['connect.twilio.number'].sudo().create({'phone_number': number})

    @contextlib.contextmanager
    def carrier(self):
        """Replace Twilio's HTTP transport; every request is answered 201."""
        sent = self.sent

        def request(client, method, url, params=None, data=None, **kwargs):
            data = dict(data or {})
            sent.append((method, url, data))
            return Response(201, json.dumps({
                'sid': 'SM%032d' % len(sent), 'account_sid': SID, 'status': 'queued', 'num_media': '0',
                'to': data.get('To'), 'from': data.get('From'), 'body': data.get('Body'),
                'error_code': None, 'error_message': None}))

        with patch.object(TwilioHttpClient, 'request', request):
            yield sent

    def client(self):
        return self.env['connect.settings'].sudo().get_client()
