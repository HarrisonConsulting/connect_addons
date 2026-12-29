# -*- coding: utf-8 -*-
"""Twilio's signed reports about an agent's leg, handled as the webhook user."""
from uuid import uuid4

from twilio.request_validator import RequestValidator

from odoo.tests import HttpCase, tagged

from odoo.addons.connect.tests.common_queue_legs import QUEUE_LOG, QueueLegReports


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
        return self._post('/twilio/webhook/callstatus', {
            'AccountSid': self.account, 'CallSid': sid, 'CallStatus': status, 'Direction': 'outbound-api',
            'Caller': '+15550199', 'Called': 'client:agent', 'From': '+15550199', 'To': 'client:agent',
            'CallDuration': '0'})

    def report_join(self, sid, task):
        return self._post('/twilio/webhook/queue/task_conference_status', {
            'AccountSid': self.account, 'StatusCallbackEvent': 'participant-join', 'CallSid': sid,
            'ConferenceSid': 'CF' + uuid4().hex, 'FriendlyName': task.conference_name})

    def _post(self, path, data):
        signature = RequestValidator('fixture').compute_signature(
            (self.base_url() + path).replace('http:', 'https:'), data)
        return self.url_open(path, data=data, headers={'X-Twilio-Signature': signature})

    def test_a_caller_who_rejoins_with_their_pin_is_offered_at_once(self):
        task = self._call()
        for _attempt in range(2):
            self._report(self._ring(task).agent_call_sid, 'busy')
        self.assertTrue(task.callback_pin)
        with self.assertNoLogs(QUEUE_LOG, 'ERROR'):
            response = self._post('/twilio/webhook/queue/verify_pin', {
                'AccountSid': self.account, 'CallSid': 'CA' + uuid4().hex, 'From': task.callback_number,
                'Digits': task.callback_pin})
        self.assertIn('<Conference', response.text)
        self.env.invalidate_all()
        self._ring(task)
