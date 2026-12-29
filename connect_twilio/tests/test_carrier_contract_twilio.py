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
from odoo.addons.connect.tests.queue.test_overflow import make_agents, make_call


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

    def twilio_legs(self, legs, in_room=(), silent=False):
        """A client on which `legs` ({sid: status}) are live. It refuses to
        cancel an answered leg, or ignores it when `silent`. Returns the
        client and the requests it accepted."""
        sent = []

        def update(sid, status):
            if status == 'canceled' and legs[sid] == 'in-progress':
                if not silent:
                    raise TwilioRestException(400, '/Calls')
            elif status == 'completed' and legs[sid] == 'ringing':
                raise TwilioRestException(400, '/Calls')
            else:
                legs[sid] = status
                sent.append((sid, status))
            return SimpleNamespace(status=legs[sid])

        def keep_open(sid, end_conference_on_exit):
            if sid not in in_room:
                raise TwilioRestException(404, '/Participants')
            self.assertFalse(end_conference_on_exit)
            sent.append((sid, 'keeps the room'))

        client = MagicMock()
        client.calls.side_effect = lambda sid: SimpleNamespace(
            update=lambda status: update(sid, status))
        client.conferences.return_value.participants.side_effect = (
            lambda sid: SimpleNamespace(
                update=lambda **values: keep_open(sid, **values)))
        patcher = patch.object(
            type(self.env['connect.settings']), 'get_client', return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)
        return client, sent

    def test_agent_legs_are_ended_after_the_commit(self):
        channels = self.env['connect.channel'].create(
            [{'sid': 'CAanswered'}, {'sid': 'CAringing'}])
        client, sent = self.twilio_legs(
            {'CAanswered': 'in-progress', 'CAringing': 'ringing'})
        postcommit = self.env.cr.postcommit
        postcommit.clear()
        self.addCleanup(postcommit.clear)
        self.Carrier._carrier_call(
            'cancel_leg', 'twilio', self.env['connect.task.reservation'], channels)
        self.assertFalse(client.calls.called)
        postcommit.run()
        self.assertCountEqual(
            sent, [('CAanswered', 'completed'), ('CAringing', 'canceled')])

    def test_loser_who_joined_before_the_cancel_leaves_the_room_open(self):
        """Its leg ends the room on exit until told otherwise, and the caller
        and the winner are in that room."""
        env = self.env(su=True)
        task = make_call(env, 'TWLOSER', make_agents(env, 'TWLOSER'))
        task.write({'state': 'assigned', 'conference_sid': 'CFroom'})
        loser = task.reservation_ids[0]
        for silent in (False, True):
            with self.subTest(silent=silent):
                _client, sent = self.twilio_legs(
                    {'CAjoined': 'in-progress', 'CAanswered': 'in-progress'},
                    in_room=('CAjoined',), silent=silent)
                self.Carrier._twilio_end_legs(loser.id, ['CAjoined', 'CAanswered'])
                self.assertEqual(sent, [
                    ('CAjoined', 'keeps the room'), ('CAjoined', 'completed'),
                    ('CAanswered', 'completed')])
        task.state = 'completed'
        _client, sent = self.twilio_legs(
            {'CAjoined': 'in-progress'}, in_room=('CAjoined',))
        self.Carrier._twilio_end_legs(loser.id, ['CAjoined'])
        self.assertEqual(sent, [('CAjoined', 'completed')],
                         'an agent who walks off ends the call')

    def test_agent_targets_put_the_desk_phone_first(self):
        user = SimpleNamespace(sip_enabled=True, client_enabled=True,
                               uri='agent@contract.sip.twilio.com')
        self.assertEqual(self.Carrier.carrier_agent_targets('twilio', user), (
            'sip:agent@contract.sip.twilio.com', 'client:agent@contract.sip.twilio.com'))
