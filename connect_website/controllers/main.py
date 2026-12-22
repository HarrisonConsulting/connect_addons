# -*- coding: utf-8 -*-
import secrets

from twilio.jwt.access_token import AccessToken
from twilio.jwt.access_token.grants import VoiceGrant

from odoo import http
from odoo.http import request


class APIConnectWidget(http.Controller):
    @http.route('/get_connect_website_config', type='jsonrpc', auth='public', sitemap=False)
    def get_connect_website_config(self):
        enabled = request.env['connect.settings'].sudo().get_param('connect_website_enable')
        number = request.env['connect.settings'].sudo().get_param('connect_website_connect_extension').number
        return {'enabled': enabled, 'number': number}

    @http.route('/get_connect_website_button_token', type='jsonrpc', auth='public', sitemap=False)
    def get_connect_website_button_token(self):
        account_sid = request.env['connect.settings'].sudo().get_param('account_sid')
        api_key = request.env['connect.settings'].sudo().get_param('twilio_api_key')
        api_secret = request.env['connect.settings'].sudo().get_param('twilio_api_secret')
        exten = request.env['connect.settings'].sudo().get_param('connect_website_connect_extension')
        domain = request.env['connect.settings'].sudo().get_param('connect_website_connect_domain')
        identity = ''.join(secrets.choice('0123456789') for _ in range(8))
        token = AccessToken(account_sid, api_key, api_secret, identity=identity, ttl=3600)
        voice_grant = VoiceGrant(
            outgoing_application_sid=domain.application.sid,
            outgoing_application_params={'GrantFullAccess': True},
            incoming_allow=True,
        )
        token.add_grant(voice_grant)
        return {'token': token.to_jwt(), 'identity': identity}
