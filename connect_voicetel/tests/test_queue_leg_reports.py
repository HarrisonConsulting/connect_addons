# -*- coding: utf-8 -*-
"""VoiceTel's signed reports about an agent's leg, handled as the webhook user."""
from unittest.mock import MagicMock, patch

from voiceml.webhooks import compute_signature

from odoo.tests import HttpCase, tagged

from odoo.addons.connect.tests.common_queue_legs import QueueLegReports
from odoo.addons.connect_voicetel.tools import signed_url


@tagged('post_install', '-at_install')
class TestVoiceTelLegReports(QueueLegReports, HttpCase):

    PROVIDER = 'voicetel'

    def set_up_carrier(self):
        settings = self.env['connect.settings']
        settings.set_param('voicetel_api_key', 'leg-test-key')
        settings.set_param('voicetel_verify_requests', True)
        settings.set_param('voicetel_auto_sync', False)
        self.startPatcher(patch.object(
            type(self.env['connect.carrier']), '_voicetel_client', return_value=MagicMock()))
        self.startPatcher(patch.object(
            type(self.env['connect.carrier']), '_carrier_agent_targets_voicetel',
            return_value=['sip:agent@hc.vml.voice.tel']))

    def connect_user_values(self, login):
        return {'voicetel_sip_enabled': False}

    def report_leg(self, sid, status):
        return self._post('/voicetel/webhook/callstatus', {
            'CallSid': sid, 'CallStatus': status, 'Direction': 'outbound-api', 'Caller': '+15550199',
            'Called': 'sip:agent@hc.vml.voice.tel', 'To': 'sip:agent@hc.vml.voice.tel', 'CallDuration': '0'})

    def report_join(self, sid, task):
        return self._post('/voicetel/webhook/queue/room_status', {
            'StatusCallbackEvent': 'participant-join', 'CallSid': sid, 'ConferenceSid': 'CFlegs',
            'FriendlyName': task.conference_name})

    def _post(self, path, data):
        signature = compute_signature('leg-test-key', signed_url(self.base_url() + path), data)
        return self.url_open(path, data=data, headers={'X-Twilio-Signature': signature})
