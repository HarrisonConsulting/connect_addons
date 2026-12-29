# -*- coding: utf-8 -*-
"""The Transcribe button of a recording asks the transcription job for the text."""
from unittest.mock import patch

from odoo.exceptions import UserError, ValidationError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestTranscribeButton(TransactionCase):

    def setUp(self):
        super().setUp()
        settings = self.env['connect.settings'].sudo()
        settings.set_param('openai_api_key', 'test-key')
        settings.set_param('transcript_calls', False)
        if hasattr(settings, 'is_openai_configured'):
            self.startPatcher(patch.object(type(settings), 'is_openai_configured', return_value=True))
        if 'connect.transcription_rule' in self.env:
            self.startPatcher(patch.object(
                type(self.env['connect.transcription_rule']), 'check_rules', return_value=False))
        Recording = type(self.env['connect.recording'])
        self.startPatcher(patch.object(Recording, '_archive_available', return_value=True))
        self.work = self.startPatcher(patch.object(
            Recording, 'transcribe_recording', autospec=True, side_effect=self._write))
        call = self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'completed', 'caller': '+15550100', 'called': '+15550101'})
        self.recording = self.env['connect.recording'].with_context(skip_transcription=True).create({
            'status': 'completed', 'call': call.id})

    @staticmethod
    def _write(recording, *_args):
        recording.write({'transcript': 'call me back', 'transcription_error': False,
                         'transcription_pending': False})

    def test_the_click_waits_for_the_job_and_a_second_one_does_not_pay(self):
        self.recording.action_transcribe()
        self.recording.action_transcribe()
        self.work.assert_not_called()
        self.assertTrue(self.recording.transcription_pending)
        self.recording._process_pending_transcription()
        self.assertEqual(self.recording.transcript, 'call me back')
        self.assertFalse(self.recording.transcription_requested)
        self.recording.action_transcribe()
        self.assertFalse(self.recording.transcription_pending)
        self.recording._process_pending_transcription()
        self.work.assert_called_once()

    def test_a_request_is_met_where_no_recording_is_transcribed_by_itself(self):
        settings = self.env['connect.settings'].sudo()
        settings.set_param('card_guard', True)
        settings.set_param('card_guard_scan_all', True)
        self.recording.action_transcribe()
        with patch.object(type(self.recording), '_scan_for_card_data') as scan:
            self.recording._process_pending_transcription()
        scan.assert_not_called()
        self.work.assert_called_once()

    def test_a_failed_transcription_is_tried_again_on_a_click(self):
        self.recording.write({'transcript': 'part of it', 'transcription_error': 'it broke',
                              'transcription_attempts': 7})
        self.recording.action_transcribe()
        self.assertEqual(self.recording.transcription_attempts, 0)
        self.recording._process_pending_transcription()
        self.assertEqual(self.recording.transcript, 'call me back')

    def test_the_reason_a_request_failed_is_shown(self):
        self.recording.action_transcribe()
        with self.assertLogs('odoo.addons.connect.models.recording', 'ERROR'):
            self.recording._transcription_raised(UserError('no such audio'))
        self.assertIn('no such audio', self.recording.transcription_error)
        self.assertFalse(self.recording.transcription_pending or self.recording.transcription_requested)

    def test_a_request_that_cannot_be_met_is_refused_at_once(self):
        self.env['connect.settings'].sudo().set_param('openai_api_key', False)
        with self.assertRaises(ValidationError):
            self.recording.action_transcribe()
        self.assertFalse(self.recording.transcription_pending)
