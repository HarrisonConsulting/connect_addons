# -*- coding: utf-8 -*-
"""Twilio meets the carrier contract."""

from types import SimpleNamespace

from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from odoo.tests import tagged

from odoo.addons.connect.tests.carrier_contract import CarrierAnswersCase, CarrierContractCase


@tagged('post_install', '-at_install')
class TestTwilioAnswers(CarrierAnswersCase):
    PROVIDER = 'twilio'


@tagged('post_install', '-at_install')
class TestTwilioCarrierContract(CarrierContractCase):
    PROVIDER = 'twilio'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['ir.config_parameter'].set_param('connect.api_url', 'https://contract.example/')

    def carrier_status_samples(self):
        return [
            ({'CallSid': 'CA_contract', 'CallStatus': 'in-progress'}, 'answered'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'completed'}, 'completed'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'busy'}, 'busy'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'no-answer'}, 'no_answer'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'failed'}, 'failed'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'canceled'}, 'canceled'),
        ]

    def carrier_unsigned_request(self):
        ICP = self.env['ir.config_parameter'].sudo()
        ICP.set_param('connect_twilio.verify_requests', 'True')
        ICP.set_param('connect_twilio.auth_token', 'contract-token')
        builder = EnvironBuilder(
            base_url='https://contract.example/', path='/twilio/webhook/queue/caller_status',
            method='POST', data={'CallSid': 'CA_contract', 'CallStatus': 'completed'})
        return Request(builder.get_environ())

    def carrier_caller_hangup_sample(self, leg_ref):
        return {'CallSid': leg_ref, 'CallStatus': 'completed'}

    def test_unsigned_request_refused(self):
        with self.assertLogs('odoo.addons.connect_twilio.models.settings', 'ERROR'):
            super().test_unsigned_request_refused()

    def test_agent_targets_put_the_desk_phone_first(self):
        user = SimpleNamespace(sip_enabled=True, client_enabled=True,
                               uri='agent@contract.sip.twilio.com')
        self.assertEqual(self.Carrier.carrier_agent_targets('twilio', user), (
            'sip:agent@contract.sip.twilio.com', 'client:agent@contract.sip.twilio.com'))
