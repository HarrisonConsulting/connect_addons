# -*- coding: utf-8 -*-
"""VoiceTel meets the carrier contract the queue and campaign engines rely on."""

from types import SimpleNamespace

from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from odoo.tests import tagged

from odoo.addons.connect.models.carrier import CARRIER_CAPABILITIES
from odoo.addons.connect.tests.carrier_contract import CarrierContractCase
from odoo.addons.connect_voicetel.models.carrier import PROVING_PARAM, VOICETEL_PROVEN

# What VoiceTel implements and opens once a live proof has passed.
PROVABLE = frozenset((
    'park', 'hold_loop', 'offer_leg', 'cancel_leg', 'bridge_winner',
    'drop_loser', 'supervise_listen', 'supervise_barge', 'unsupervise',
))

# What VoiceTel does not implement, and so never offers.
MISSING = frozenset((
    'supervise_whisper', 'originate_callback', 'campaign_originate',
    'park_call', 'retrieve_call', 'end_leg',
    'amd', 'chat', 'campaign_gather',
))


class VoiceTelContractMixin:
    PROVIDER = 'voicetel'

    def carrier_status_samples(self):
        return [
            ({'CallSid': 'CA_contract', 'CallStatus': 'in-progress'}, 'answered'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'completed'}, 'completed'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'complete'}, 'completed'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'busy'}, 'busy'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'no-answer'}, 'no_answer'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'failed'}, 'failed'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'canceled'}, 'canceled'),
            ({'CallSid': 'CA_contract', 'CallStatus': 'cancelled'}, 'canceled'),
        ]

    def carrier_unsigned_request(self):
        Settings = self.env['connect.settings']
        Settings.set_param('voicetel_verify_requests', True)
        Settings.set_param('voicetel_api_key', 'contract-key')
        builder = EnvironBuilder(
            base_url='https://contract.example/',
            path='/voicetel/webhook/queue/room_status', method='POST',
            data={'CallSid': 'CA_contract', 'CallStatus': 'completed'})
        return Request(builder.get_environ())

    def carrier_caller_hangup_sample(self, leg_ref):
        return {'CallSid': leg_ref, 'CallStatus': 'completed'}

    def test_unsigned_request_refused(self):
        with self.assertLogs('odoo.addons.connect_voicetel.models.carrier', 'ERROR'):
            super().test_unsigned_request_refused()


@tagged('post_install', '-at_install')
class TestVoiceTelCarrierContract(VoiceTelContractMixin, CarrierContractCase):
    """The contract with only what VoiceTel offers before a live proof."""

    def test_offered_before_proof(self):
        caps = self.Carrier.carrier_capabilities('voicetel')
        self.assertEqual({cap for cap, on in caps.items() if on}, VOICETEL_PROVEN)

    def test_missing_capabilities_are_declared(self):
        self.assertEqual(
            PROVABLE | MISSING | VOICETEL_PROVEN, frozenset(CARRIER_CAPABILITIES))
        self.env['ir.config_parameter'].sudo().set_param(
            PROVING_PARAM, ','.join(sorted(PROVABLE | MISSING)))
        caps = self.Carrier.carrier_capabilities('voicetel')
        self.assertFalse(any(caps[cap] for cap in MISSING),
                         'a capability VoiceTel lacks must stay off when asked for')
        self.assertTrue(all(caps[cap] for cap in PROVABLE))

    def test_agent_targets_ring_the_sip_address(self):
        user = SimpleNamespace(
            voicetel_sip_enabled=True, voicetel_username='agent',
            voicetel_domain=True, voicetel_uri='agent@hc.vml.voice.tel')
        self.assertEqual(self.Carrier.carrier_agent_targets('voicetel', user),
                         ('sip:agent@hc.vml.voice.tel',))
        user.voicetel_sip_enabled = False
        self.assertEqual(self.Carrier.carrier_agent_targets('voicetel', user), ())


@tagged('post_install', '-at_install')
class TestVoiceTelCarrierContractProving(VoiceTelContractMixin, CarrierContractCase):
    """The same contract with every implemented capability opened, as on a
    database running the live proof."""

    def setUp(self):
        super().setUp()
        self.env['ir.config_parameter'].sudo().set_param(
            PROVING_PARAM, ','.join(sorted(PROVABLE)))
