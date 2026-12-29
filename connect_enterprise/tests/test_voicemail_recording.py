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

    def _jobs(self):
        return self.env['queue.job'].sudo().search(
            [('method_name', '=', '_transcribe_voicemail_job')]).filtered(lambda job: job.records == self.call)

    def _sweep(self):
        self.call._recover_lost_voicemail_transcription()

    def _end_jobs(self, state):
        self.env.flush_all()
        self.env.cr.execute('UPDATE queue_job SET state = %s WHERE id IN %s', (state, tuple(self._jobs().ids)))
        self.env.invalidate_all()

    def test_a_voicemail_whose_job_lives_is_left_to_it(self):
        for state in ('pending', 'enqueued', 'started'):
            self._end_jobs(state)
            self._sweep()
            self.assertEqual(len(self._jobs()), 1)

    def test_a_voicemail_whose_job_is_gone_is_queued_once_more(self):
        for state in ('cancelled', 'failed'):
            with self.subTest(state):
                self.call.write({'voicemail_url': '/connect/recording/%d?%s' % (self.recording.id, state)})
                self._end_jobs(state)
                before = len(self._jobs())
                self._sweep()
                self._sweep()
                self.assertEqual(len(self._jobs()), before + 1)
                self.assertEqual(self.call.voicemail_transcription_state, 'pending')
                self._end_jobs(state)
                self._sweep()
                self.assertEqual(len(self._jobs()), before + 1, 'a voicemail lost twice was queued again')
                self.assertEqual(self.call.voicemail_transcription_state, 'failed')
                self.assertTrue(self.call.voicemail_transcription_error)
        self.client.audio.transcriptions.with_raw_response.create.assert_not_called()

    def test_the_sweep_never_sends_a_voicemail_that_has_its_text(self):
        self._job()._transcribe_voicemail_job()
        self.call.voicemail_transcription_state = 'pending'
        self._end_jobs('failed')
        self._sweep()
        self.assertEqual(len(self._jobs()), 1)
        self.assertEqual((self.call.voicemail_transcription_state, self.call.voicemail_transcript),
                         ('transcribed', 'call me back'))
        self.client.audio.transcriptions.with_raw_response.create.assert_called_once()

    def test_the_sweep_looks_only_at_voicemails_without_a_live_job(self):
        with patch.object(type(self.call), '_recover_lost_voicemail_transcription', autospec=True) as recover:
            self.env['connect.call']._recover_lost_voicemail_transcriptions(limit=None)
            self.assertNotIn(self.call, [call.args[0] for call in recover.call_args_list])
            self._end_jobs('failed')
            self.env['connect.call']._recover_lost_voicemail_transcriptions(limit=None)
            self.assertIn(self.call, [call.args[0] for call in recover.call_args_list])

    def test_the_recording_sweep_looks_for_lost_voicemails(self):
        with patch.object(type(self.call), '_recover_lost_voicemail_transcriptions') as sweep:
            self.env['connect.recording']._cron_transcribe_recordings(limit=0)
        sweep.assert_called_once()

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
        self.assertFalse(self.call.voicemail_transcript, 'the button did the work itself')
        self._job()._transcribe_voicemail_job()
        self.assertEqual(self.call.voicemail_transcript, 'from the button')
        self.assertIn('Asks for a call back.', self.call.summary)
        self.assertFalse(self.call.voicemail_transcription_requested)

    def test_a_second_click_does_not_pay_again(self):
        self.client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='Asks for a call back.'))],
            usage=None)
        speech = self.client.audio.transcriptions.with_raw_response.create
        self.call.action_transcribe()
        self.call.action_transcribe()
        self.assertEqual(len(self._jobs()), 1)
        self._end_jobs('started')
        self.call.action_transcribe()
        self.assertEqual(len(self._jobs()), 1, 'a click queued a second job beside the one that runs')
        self._job()._transcribe_voicemail_job()
        self._end_jobs('done')
        self.call.action_transcribe()
        self.assertEqual(len(self._jobs()), 1)
        speech.assert_called_once()
        self.client.chat.completions.create.assert_called_once()

    def test_a_click_on_a_text_without_a_summary_pays_for_the_summary_only(self):
        self._job()._transcribe_voicemail_job()
        self._end_jobs('done')
        self.client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='Asks for a call back.'))],
            usage=None)
        self.call.action_transcribe()
        self._job()._transcribe_voicemail_job()
        self.assertIn('Asks for a call back.', self.call.summary)
        self.client.audio.transcriptions.with_raw_response.create.assert_called_once()

    def test_a_click_after_a_failure_tries_again(self):
        self.client.audio.transcriptions.with_raw_response.create.side_effect = [
            _status_error(400), _raw('call me back')]
        self._job()._transcribe_voicemail_job()
        self._end_jobs('done')
        self.assertEqual(self.call.voicemail_transcription_state, 'failed')
        self.call.action_transcribe()
        self.assertEqual(self.call.voicemail_transcription_state, 'pending')
        self.assertFalse(self.call.voicemail_transcription_error)
        self._job()._transcribe_voicemail_job()
        self.assertEqual(self.call.voicemail_transcript, 'call me back')

    def test_a_request_whose_job_is_gone_ends(self):
        self._job()._transcribe_voicemail_job()
        self._end_jobs('done')
        self.call.action_transcribe()
        for _loss in range(2):
            self._end_jobs('failed')
            self._sweep()
        self.assertFalse(self.call.voicemail_transcription_requested)
        self.assertEqual(self.call.voicemail_transcription_state, 'transcribed')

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
