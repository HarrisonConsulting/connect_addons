# -*- coding: utf-8 -*-
"""Twilio's signed reports about an agent's leg, handled as the webhook user."""
from uuid import uuid4

from twilio.request_validator import RequestValidator

from odoo.tests import HttpCase, tagged

from odoo.addons.connect.tests.common_queue_legs import QueueLegReports


@tagged('post_install', '-at_install')
class TestTwilioLegReports(QueueLegReports, HttpCase):

    PROVIDER = 'twilio'
    OVERFLOW = 'callback'
    OVERFLOW_ACTIONS = ['redirect_leg', 'originate_callback']

    def set_up_carrier(self):
        self.account = 'AC' + uuid4().hex
        settings = self.env['connect.settings'].sudo()
        for name, value in {'twilio_signature_mode': 'token', 'account_sid': self.account,
                            'twilio_verify_requests': True, 'auth_token': 'fixture'}.items():
            settings.set_param(name, value)
        self.domain = self.env['connect.twilio.domain'].with_context(no_twilio_create=True).create({
            'friendly_name': 'Leg reports', 'subdomain': 'legreports'})

    def connect_user_values(self, login):
        return {'username': login, 'domain': self.domain.id, 'sip_enabled': False, 'client_enabled': True}

    def report_leg(self, sid, status):
        path = '/twilio/webhook/callstatus'
        data = {'AccountSid': self.account, 'CallSid': sid, 'CallStatus': status, 'Direction': 'outbound-api',
                'Caller': '+15550199', 'Called': 'client:agent', 'From': '+15550199', 'To': 'client:agent',
                'CallDuration': '0'}
        signature = RequestValidator('fixture').compute_signature(
            (self.base_url() + path).replace('http:', 'https:'), data)
        return self.url_open(path, data=data, headers={'X-Twilio-Signature': signature})
