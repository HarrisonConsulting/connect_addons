# -*- coding: utf-8 -*-
"""Twilio meets the carrier contract."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from twilio.base.exceptions import TwilioRestException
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

    def test_move_says_whether_twilio_refused_or_did_not_answer(self):
        queue = self.env['connect.queue'].create({'name': 'Contract move'})
        transport = SimpleNamespace(timeout=15)
        client = MagicMock()
        client.http_client = SimpleNamespace(inner=transport)
        update = client.calls.return_value.update
        with patch.object(type(self.env['connect.settings']), 'get_client',
                          return_value=client), \
                self.assertLogs('odoo.addons.connect_twilio.models.queue_carrier', 'ERROR'):
            for error, moved in (
                    (TwilioRestException(404, '/Calls'), False),
                    (TwilioRestException(503, '/Calls'), None),
                    (requests.exceptions.ReadTimeout(), None),
                    (None, True)):
                update.side_effect = error
                self.assertIs(queue._push_twiml_to_call('CAmove', '<Response/>'), moved)
        self.assertEqual(transport.timeout, 5)

    def test_agent_legs_are_ended_after_the_commit(self):
        """A ringing leg refuses `completed` and is canceled instead."""
        channels = self.env['connect.channel'].create(
            [{'sid': 'CAanswered'}, {'sid': 'CAringing'}])
        sent = []

        def update(sid, status):
            if (sid, status) == ('CAringing', 'completed'):
                raise ValueError('not in progress')
            sent.append((sid, status))

        client = MagicMock()
        client.calls.side_effect = lambda sid: SimpleNamespace(
            update=lambda status: update(sid, status))
        postcommit = self.env.cr.postcommit
        postcommit.clear()
        self.addCleanup(postcommit.clear)
        with patch.object(type(self.env['connect.settings']), 'get_client',
                          return_value=client):
            self.Carrier._carrier_call(
                'cancel_leg', 'twilio', self.env['connect.task.reservation'], channels)
            self.assertFalse(client.calls.called)
            postcommit.run()
        self.assertCountEqual(
            sent, [('CAanswered', 'completed'), ('CAringing', 'canceled')])

    def test_agent_targets_put_the_desk_phone_first(self):
        user = SimpleNamespace(sip_enabled=True, client_enabled=True,
                               uri='agent@contract.sip.twilio.com')
        self.assertEqual(self.Carrier.carrier_agent_targets('twilio', user), (
            'sip:agent@contract.sip.twilio.com', 'client:agent@contract.sip.twilio.com'))
