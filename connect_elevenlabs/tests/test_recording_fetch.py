# -*- coding: utf-8 -*-
"""The transcription fetch goes through the shared trusted media fetch."""

from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

FETCH = 'odoo.addons.connect_elevenlabs.models.recording.fetch_trusted_media'


@tagged('post_install', '-at_install')
class TestRecordingFetch(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env['connect.settings'].sudo().set_param('transcript_provider', 'elevenlabs')
        self.recording = self.env['connect.recording'].with_context(
            skip_transcription=True).create({'media_url': 'https://evil.test/RE1?sig=secret'})

    def test_untrusted_media_is_not_fetched_and_the_error_names_no_url(self):
        with patch('odoo.addons.connect.models.media_fetch.requests.get') as get, \
                patch.object(type(self.env['connect.settings']), 'get_elevenlabs_client'):
            self.recording.transcribe_recording('key', 'prompt')
        get.assert_not_called()
        self.assertTrue(self.recording.transcription_error)
        self.assertNotIn('secret', self.recording.transcription_error)

    def test_a_failed_fetch_is_stored_without_the_signed_url(self):
        error = ValueError('failed https://carrier.test/RE1?X-Amz-Signature=secret')
        with patch(FETCH, side_effect=error), \
                patch.object(type(self.env['connect.settings']), 'get_elevenlabs_client'):
            self.recording.transcribe_recording('key', 'prompt')
        self.assertEqual(self.recording.transcription_error, 'failed carrier.test')
