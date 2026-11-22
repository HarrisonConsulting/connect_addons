# -*- coding: utf-8 -*-
"""Twilio contact-gate tests: the real SDK and the real gated client, with
only the carrier's HTTP replaced."""
import contextlib
import json
from unittest.mock import patch

from twilio.http.http_client import TwilioHttpClient
from twilio.http.response import Response

from odoo.addons.connect.tests.common_contact import ContactCommon

from ..models.message import CARRIER_OPTOUT_PARAM

SID = 'AC' + '1' * 32


class TwilioContactCommon(ContactCommon):

    def setUp(self):
        super().setUp()
        icp = self.env['ir.config_parameter'].sudo()
        icp.set_param('connect_twilio.account_sid', SID)
        icp.set_param('connect_twilio.auth_token', 'token')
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
            sent.append((method, url, dict(data or {})))
            return Response(201, json.dumps({'sid': 'SM%032d' % len(sent), 'status': 'queued',
                                             'error_code': None, 'error_message': None}))

        with patch.object(TwilioHttpClient, 'request', request):
            yield sent

    def client(self):
        return self.env['connect.settings'].sudo().get_client()

    def license_ok(self):
        return patch.object(type(self.env['oduist.license']), 'check_license', return_value=True)
