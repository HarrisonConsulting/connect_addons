# -*- coding: utf-8 -*-
"""A voicemail held by a recording is transcribed by a queued job that survives an outage."""
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai

from odoo.tests import TransactionCase, tagged

from odoo.addons.queue_job.exception import RetryableJobError


def _status_error(status):
    request = httpx.Request('POST', 'https://gateway.test/v1/audio/transcriptions')
    return openai.APIStatusError(
        'gateway answered %s' % status, response=httpx.Response(status, request=request), body=None)


def _raw(text):
    """What with_raw_response.create returns: headers and parse()."""
    return SimpleNamespace(headers={}, parse=lambda: SimpleNamespace(
        segments=[SimpleNamespace(text=text)], duration=2.0))


@tagged('post_install', '-at_install')
class TestVoicemailFromRecording(TransactionCase):

    def setUp(self):
        super().setUp()
        settings = self.env['connect.settings'].sudo()
        settings.set_param('openai_api_key', 'test-key')
        settings.set_param('card_guard', True)
        self.client = MagicMock()
        self.client.audio.transcriptions.with_raw_response.create.return_value = _raw('call me back')
        self.startPatcher(patch.object(
            type(settings), 'get_openai_client', autospec=True, return_value=self.client))
        # The job commits its result; a test cursor must not.
        self.startPatcher(patch.object(
            self.registry['ir.cron'], '_commit_progress', return_value=float('inf')))
        Recording = type(self.env['connect.recording'])
        # The audio lives only in an archive behind the media seam.
        self.startPatcher(patch.object(
            Recording, '_archive_available', autospec=True, return_value=True))
        self.fetch = self.startPatcher(patch.object(
            Recording, '_fetch_media_to', autospec=True,
            side_effect=lambda record, media: media.write(b'RIFFarchived')))
        self.call = self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'no-answer',
            'caller': '+15551234567', 'called': '+15559876543'})
        self.recording = self.env['connect.recording'].with_context(
            skip_transcription=True).create({'status': 'completed', 'call': self.call.id})
        self.call.write({
            'voicemail_url': '/connect/recording/%d' % self.recording.id,
            'voicemail_recording_id': self.recording.id})

    def _job(self, retry=0):
        job = self.env['queue.job'].sudo().search(
            [('method_name', '=', '_transcribe_voicemail_job')], order='id desc', limit=1)
        self.env.cr.execute('UPDATE queue_job SET retry = %s WHERE id = %s', (retry, job.id))
        job.invalidate_recordset(['retry'])
        return self.call.with_context(job_uuid=job.uuid)

    def test_the_write_queues_a_job_and_calls_nothing(self):
        jobs = self.env['queue.job'].sudo().search(
            [('method_name', '=', '_transcribe_voicemail_job')])
        self.assertIn(self.call, jobs.mapped('records'))
        self.client.audio.transcriptions.with_raw_response.create.assert_not_called()

    def test_the_job_transcribes_from_the_recording(self):
        self._job()._transcribe_voicemail_job()
        self.assertEqual(self.call.voicemail_transcript, 'call me back')
        self.assertFalse(self.call.voicemail_transcription_error)
        self.assertEqual(self.fetch.call_args.args[0], self.recording)

    def test_a_502_is_retried_and_then_succeeds(self):
        answer = self.client.audio.transcriptions.with_raw_response.create.return_value
        self.client.audio.transcriptions.with_raw_response.create.side_effect = [_status_error(502), answer]
        with self.assertRaises(RetryableJobError):
            self._job()._transcribe_voicemail_job()
        self.assertFalse(self.call.voicemail_transcription_error)
        self._job(retry=1)._transcribe_voicemail_job()
        self.assertEqual(self.call.voicemail_transcript, 'call me back')

    def test_the_last_attempt_records_the_error(self):
        self.client.audio.transcriptions.with_raw_response.create.side_effect = _status_error(502)
        with self.assertLogs('odoo.addons.connect.models.recording', 'WARNING'):
            self._job(retry=7)._transcribe_voicemail_job()
        self.assertIn('502', self.call.voicemail_transcription_error)

    def test_a_permanent_error_is_recorded_at_once(self):
        self.client.audio.transcriptions.with_raw_response.create.side_effect = _status_error(400)
        with self.assertLogs('odoo.addons.connect.models.recording', 'WARNING'):
            self._job()._transcribe_voicemail_job()
        self.assertIn('400', self.call.voicemail_transcription_error)

    def test_the_transcript_of_a_job_is_masked(self):
        self.client.audio.transcriptions.with_raw_response.create.return_value = _raw(
            'my card is 4111 1111 1111 1111')
        with self.assertLogs('odoo.addons.connect.models.recording', 'WARNING'):
            self._job()._transcribe_voicemail_job()
        self.assertEqual(self.call.voicemail_transcript, 'my card is [card ending 1111]')

    def test_the_recording_waits_out_a_502(self):
        self.recording.write({'transcription_pending': True})
        answer = SimpleNamespace(segments=[SimpleNamespace(text='call me back')], duration=2.0)
        self.client.audio.transcriptions.create.side_effect = [_status_error(502), answer]
        self.env['connect.recording'].search(
            [('id', '!=', self.recording.id)]).write({'transcription_pending': False})
        with patch.object(self.env.cr, 'commit'), \
                patch.object(type(self.env['connect.transcription_rule']), 'check_rules',
                             return_value=True):
            self.env['connect.recording']._cron_transcribe_recordings()
            self.assertTrue(self.recording.transcription_pending)
            self.assertEqual(self.recording.transcription_attempts, 1)
            self.assertFalse(self.recording.transcription_error)
            self.recording.write({'transcription_retry_at': False})
            self.env['connect.recording']._cron_transcribe_recordings()
        self.assertFalse(self.recording.transcription_pending)
        self.assertIn('call me back', self.recording.transcript)
        self.assertEqual(self.recording.transcription_attempts, 0)

    def test_the_recording_records_the_error_on_the_last_attempt(self):
        self.recording.write({'transcription_attempts': 7})
        self.client.audio.transcriptions.create.side_effect = _status_error(502)
        with self.assertLogs('odoo.addons.connect.models.recording', 'WARNING'):
            self.recording.transcribe_recording('test-key', 'Summarize')
        self.assertIn('502', self.recording.transcription_error)
        self.assertFalse(self.recording.transcription_retry_at)
        self.assertEqual(self.recording.card_scan_state, 'error')

    def test_the_recording_transcript_is_taken_once_it_exists(self):
        self.recording.write({'transcript': 'call me back after lunch'})
        self._job()._transcribe_voicemail_job()
        self.assertEqual(self.call.voicemail_transcript, 'call me back after lunch')
        self.client.audio.transcriptions.with_raw_response.create.assert_not_called()

    def test_the_job_waits_while_the_recording_is_queued(self):
        self.recording.write({'transcription_pending': True})
        for retry, seconds in enumerate((10, 30, 60, 300, 900, 3600, 3600)):
            with self.assertRaises(RetryableJobError) as waiting:
                self._job(retry=retry)._transcribe_voicemail_job()
            self.assertEqual(waiting.exception.seconds, seconds)
        self.client.audio.transcriptions.with_raw_response.create.assert_not_called()
        self._job(retry=7)._transcribe_voicemail_job()
        self.assertEqual(self.call.voicemail_transcript, 'call me back')

    def test_a_recording_removed_after_transcription_leaves_its_transcript(self):
        self.recording.write({'transcript': 'kept on the call'})
        self.recording.unlink()
        self.assertFalse(self.call.voicemail_recording_id)
        self._job()._transcribe_voicemail_job()
        self.assertEqual(self.call.voicemail_transcript, 'kept on the call')
        self.client.audio.transcriptions.with_raw_response.create.assert_not_called()

    def test_a_transcribed_voicemail_is_not_transcribed_again(self):
        self._job()._transcribe_voicemail_job()
        self.call.write({'voicemail_url': self.call.voicemail_url})
        self._job()._transcribe_voicemail_job()
        self.client.audio.transcriptions.with_raw_response.create.assert_called_once()

    def test_a_new_voicemail_on_the_call_is_transcribed_afresh(self):
        self._job()._transcribe_voicemail_job()
        self.assertEqual(self.call.voicemail_transcript, 'call me back')
        recording = self.env['connect.recording'].with_context(skip_transcription=True).create(
            {'status': 'completed', 'call': self.call.id, 'transcript': 'a second message'})
        self.call.write({'voicemail_url': '/connect/recording/%d' % recording.id,
                         'voicemail_recording_id': recording.id})
        self.assertFalse(self.call.voicemail_transcript)
        self._job()._transcribe_voicemail_job()
        self.assertEqual(self.call.voicemail_transcript, 'a second message')

    def test_the_transcribe_button_fills_the_voicemail_of_a_recording(self):
        self.recording.write({'transcript': 'from the button'})
        self.client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='Asks for a call back.'))],
            usage=None)
        self.call.action_transcribe()
        self.assertEqual(self.call.voicemail_transcript, 'from the button')

    def _reported_twice(self):
        """A voicemail the carrier also reports as a recording of the call, the voicemail first."""
        settings = self.env['connect.settings'].sudo()
        settings.set_param('transcript_calls', True)
        url = 'https://carrier.test/message'
        self.recording.unlink()
        self.call.write({'voicemail_url': url, 'voicemail_recording_id': False})
        audio = self.startPatcher(patch.object(
            type(self.call), '_download_voicemail_audio', autospec=True))
        audio.side_effect = lambda call: self._audio()
        return self.env['connect.recording'].create(
            {'status': 'completed', 'call': self.call.id, 'media_url': url})

    @staticmethod
    def _audio():
        with NamedTemporaryFile(delete=False, suffix='.wav') as file:
            file.write(b'RIFF')
        return file.name

    def test_a_recording_that_repeats_the_voicemail_is_not_queued(self):
        recording = self._reported_twice()
        self.assertFalse(recording.transcription_pending)
        self._job()._transcribe_voicemail_job()
        self.assertEqual(self.call.voicemail_transcript, 'call me back')
        self.assertFalse(recording.transcription_pending)
        other = self.env['connect.recording'].create(
            {'status': 'completed', 'call': self.call.id, 'media_url': 'https://carrier.test/other'})
        self.assertTrue(other.transcription_pending)

    def test_a_recording_that_repeats_card_data_is_queued_to_be_silenced(self):
        recording = self._reported_twice()
        self.client.audio.transcriptions.with_raw_response.create.return_value = _raw(
            'my card is 4111 1111 1111 1111')
        with self.assertLogs('odoo.addons.connect.models.recording', 'WARNING'):
            self._job()._transcribe_voicemail_job()
        self.assertTrue(self.call.voicemail_card_data)
        self.assertTrue(recording.transcription_pending)
