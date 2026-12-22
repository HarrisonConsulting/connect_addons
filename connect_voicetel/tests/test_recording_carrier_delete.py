# -*- coding: utf-8 -*-
"""VoiceML deletes its copy of a recording once ours is verified. No HTTP leaves the test."""
from unittest.mock import MagicMock, patch

from voiceml.exceptions import NotFoundError, ServerError

from odoo.tests import tagged

from .common import VoiceTelTestCommon

RECORDING_URL = 'https://voiceml.voicetel.com/2010-04-01/Accounts/AC1/Recordings/REdelete1'


@tagged('at_install', '-post_install')
class TestVoiceTelRecordingCarrierDelete(VoiceTelTestCommon):

    def setUp(self):
        super().setUp()
        settings = self.env['connect.settings'].sudo()
        settings.set_param('voicetel_account_sid', 'AC1')
        settings.set_param('voicetel_api_key', 'key')
        self.client = MagicMock()
        self.client.__enter__.return_value = self.client
        self.startPatcher(patch.object(
            type(self.env['connect.settings']), 'get_voicetel_client',
            return_value=self.client))
        self.recording = self.env['connect.recording'].with_context(
            skip_transcription=True).create({
                'sid': 'REdelete1',
                'media_url': RECORDING_URL,
            })

    def test_voicetel_media_host_is_a_voicetel_recording(self):
        self.assertTrue(self.recording._provider_owns_copy())

    def test_other_hosts_are_not(self):
        for url in ('https://bucket.s3.amazonaws.com/REdelete1.wav',
                    'http://voiceml.voicetel.com/Recordings/REdelete1',
                    False):
            self.recording.media_url = url
            self.assertFalse(self.recording._voicetel_owns_recording(), url)

    def test_delete_calls_the_recording_resource(self):
        self.assertTrue(self.recording._provider_delete_copy())
        self.client.recordings.delete.assert_called_once_with('REdelete1')
        self.client.__exit__.assert_called_once()

    def test_404_counts_as_deleted(self):
        self.client.recordings.delete.side_effect = NotFoundError('not found', status_code=404)
        self.assertTrue(self.recording._provider_delete_copy())

    def test_other_errors_raise(self):
        self.client.recordings.delete.side_effect = ServerError('down', status_code=500)
        with self.assertRaises(ServerError):
            self.recording._provider_delete_copy()
