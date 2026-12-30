# -*- coding: utf-8 -*-
import base64
import io
import os
import tempfile
import wave
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged, new_test_user

from odoo.addons.connect.models.recording import silence_wav_spans


def _tone():
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(b'\x7f\x7f' * 8000)
    return buffer.getvalue()


@tagged('post_install', '-at_install')
class TestRecordingMarks(TransactionCase):

    def setUp(self):
        super().setUp()
        self.startPatcher(patch.object(
            type(self.env['ir.cron']), '_commit_progress', autospec=True, return_value=60.0))

    def test_pause_until_resume_and_stop_until_end(self):
        Mark = self.env['connect.recording.mark']

        class _Point:
            def __init__(self, kind, offset_ms):
                self.kind = kind
                self.offset_ms = offset_ms

        spans = Mark.spans_ms([
            _Point('start', 0),
            _Point('pause', 1000),
            _Point('resume', 2500),
            _Point('stop', 4000),
        ], 8000)
        self.assertEqual(spans, [(1000, 2500), (4000, 8000)])

    def test_wav_span_is_silenced(self):
        original = _tone()
        redacted = silence_wav_spans(original, [(0, 500)])
        with wave.open(io.BytesIO(redacted), 'rb') as reader:
            frames = reader.readframes(reader.getnframes())
        self.assertEqual(frames[:8000], b'\x00' * 8000)
        self.assertNotEqual(frames[8000:8002], b'\x00\x00')

    def _recording(self, **values):
        values.setdefault('status', 'completed')
        return self.env['connect.recording'].with_context(skip_transcription=True).create(values)

    def _spans(self, spans=((0, 500),)):
        return patch.object(
            type(self.env['connect.recording']), '_redaction_spans', autospec=True,
            return_value=list(spans))

    def _cron(self):
        self.env['connect.recording']._cron_redact_recordings()

    def test_an_attachment_write_with_spans_is_pending_and_fetches_nothing(self):
        with self._spans(), patch(
                'odoo.addons.connect.models.recording.fetch_trusted_media',
                side_effect=AssertionError('no fetch in the write')) as fetch:
            recording = self._recording(
                recording_attachment=base64.b64encode(_tone()),
                media_url='https://carrier.test/r.wav')
            recording.write({'duration': 1})
        fetch.assert_not_called()
        self.assertEqual(recording.redaction_state, 'pending')
        self.assertTrue(recording.redaction_pending_since)
        self.assertEqual(base64.b64decode(recording.recording_attachment), _tone())

    def test_a_recording_without_spans_stays_none(self):
        recording = self._recording(recording_attachment=base64.b64encode(_tone()))
        self.assertEqual(recording.redaction_state, 'none')

    def test_the_cron_silences_a_pending_recording(self):
        original = _tone()
        with self._spans():
            recording = self._recording(recording_attachment=base64.b64encode(original))
            self.assertEqual(recording.redaction_state, 'pending')
            self._cron()
        self.assertEqual(recording.redaction_state, 'silenced')
        self.assertTrue(recording.redaction_silenced_at)
        self.assertEqual(recording.redaction_attempts, 0)
        self.assertEqual(base64.b64decode(recording.recording_attachment),
                         silence_wav_spans(original, [(0, 500)], fill='tone'))

    def test_redaction_reads_audio_held_only_by_the_storage_seam(self):
        recording = self._recording(media_url='https://carrier.test/r.wav')
        original = _tone()
        with tempfile.NamedTemporaryFile(delete=False, suffix='.wav') as media:
            media.write(original)
        with self._spans(), patch.object(
                type(recording), '_download_recording_audio', return_value=media.name):
            recording._redact_stored_audio()
        self.assertEqual(recording.redaction_state, 'silenced')
        self.assertFalse(os.path.exists(media.name))
        self.assertEqual(base64.b64decode(recording.recording_attachment),
                         silence_wav_spans(original, [(0, 500)], fill='tone'))

    def _assert_failed(self, recording, note):
        self.assertEqual(recording.redaction_state, 'failed')
        self.assertTrue(recording.redaction_note.startswith(note), recording.redaction_note)
        self.assertEqual(recording.redaction_attempts, 1)
        wait = recording.redaction_next_at - fields.Datetime.now()
        self.assertTrue(timedelta(minutes=4) < wait <= timedelta(minutes=5), wait)

    def test_failed_seam_read_is_a_failed_state_with_a_backoff(self):
        recording = self._recording(media_url='https://carrier.test/r.wav')
        with self._spans(), patch.object(
                type(recording), '_download_recording_audio',
                side_effect=ValueError('no https://u:p@carrier.test/r.wav?sig=1')):
            recording._redact_stored_audio()
        self.assertFalse(recording.recording_attachment)
        self._assert_failed(recording, 'Could not fetch audio')
        self.assertNotIn('u:p', recording.redaction_note)

    def test_truncated_wav_is_a_failed_state_with_a_backoff(self):
        truncated = _tone()[:24]
        recording = self._recording(recording_attachment=base64.b64encode(truncated))
        with self._spans():
            recording._redact_stored_audio()
        self._assert_failed(recording, 'Could not read wav')
        self.assertEqual(base64.b64decode(recording.recording_attachment), truncated)

    def test_mp3_is_a_failed_state_with_a_backoff(self):
        mp3 = b'ID3' + bytes(32)
        recording = self._recording(recording_attachment=base64.b64encode(mp3))
        with self._spans():
            recording._redact_stored_audio()
        self._assert_failed(recording, 'Audio is not wav')
        self.assertEqual(base64.b64decode(recording.recording_attachment), mp3)

    def test_no_audio_yet_is_a_failed_state_with_a_backoff(self):
        recording = self._recording()
        with self._spans():
            recording._redact_stored_audio()
        self._assert_failed(recording, 'No audio to silence yet')

    def test_a_failed_recording_waits_for_its_next_try(self):
        recording = self._recording(recording_attachment=base64.b64encode(b'ID3' + bytes(32)))
        with self._spans():
            recording._redact_stored_audio()
            attempts = recording.redaction_attempts
            self._cron()
            self.assertEqual(recording.redaction_attempts, attempts)
            recording.redaction_next_at = fields.Datetime.now() - timedelta(minutes=1)
            self._cron()
            self.assertEqual(recording.redaction_attempts, attempts + 1)
        wait = recording.redaction_next_at - fields.Datetime.now()
        self.assertTrue(timedelta(minutes=29) < wait <= timedelta(minutes=30), wait)

    def test_a_raising_recording_does_not_stop_the_ones_behind_it(self):
        audio = base64.b64encode(_tone())
        with self._spans():
            broken = self._recording(recording_attachment=audio)
            behind = self._recording(recording_attachment=audio)
            (broken | behind).redaction_next_at = fields.Datetime.now() - timedelta(minutes=1)
            original = type(broken)._redact_stored_audio

            def redact(recording):
                if recording == broken:
                    raise ValueError('boom https://u:p@carrier.test/r.wav?sig=1')
                return original(recording)

            with patch.object(type(broken), '_redact_stored_audio', autospec=True,
                              side_effect=redact):
                self._cron()
        self.assertEqual(behind.redaction_state, 'silenced')
        self.assertEqual(broken.redaction_state, 'failed')
        self.assertEqual(broken.redaction_attempts, 1)
        self.assertTrue(broken.redaction_note.startswith('Silencing failed'))
        self.assertNotIn('u:p', broken.redaction_note)
        self.assertTrue(broken.redaction_next_at > fields.Datetime.now())

    def test_a_mark_after_silencing_makes_the_recording_pending_again(self):
        channel_call = self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'completed',
            'caller': '+15551234567', 'called': '+15559876543'})
        recording = self._recording(
            call=channel_call.id, duration=8, start_time=fields.Datetime.now(),
            recording_attachment=base64.b64encode(_tone()))
        Mark = self.env['connect.recording.mark']
        Mark.create({'call': channel_call.id, 'kind': 'pause',
                     'occurred_at': recording.start_time, 'offset_ms': 0})
        self.assertEqual(recording.redaction_state, 'pending')
        self._cron()
        self.assertEqual(recording.redaction_state, 'silenced')
        Mark.create({'call': channel_call.id, 'kind': 'stop',
                     'occurred_at': recording.start_time + timedelta(seconds=2)})
        self.assertEqual(recording.redaction_state, 'pending')

    def test_silence_now_is_for_administrators(self):
        recording = self._recording()
        plain = new_test_user(self.env, login='redact_plain', groups='base.group_user')
        with self.assertRaises(AccessError):
            recording.with_user(plain).action_redact_now()
        admin = new_test_user(
            self.env, login='redact_admin', groups='base.group_user,connect.group_admin')
        self.assertTrue(recording.with_user(admin).action_redact_now())

    def test_record_all_calls_overrides_a_user_opt_out(self):
        settings = self.env['connect.settings'].sudo()
        odoo_user = new_test_user(
            self.env, login='rec_all_user', groups='base.group_user')
        user = self.env['connect.user'].with_context(
            no_clear_cache=True, no_twilio_create=True, default_client_enabled=False).create({
                'user': odoo_user.id,
                'record_calls': False,
            })
        settings.set_param('record_all_calls', True)
        self.assertTrue(settings.calls_are_recorded(user=user))
        settings.set_param('record_all_calls', False)
        self.assertFalse(settings.calls_are_recorded(user=user))
        self.assertEqual(
            self.env['ir.config_parameter'].sudo().get_param('connect.record_all_calls'),
            'False',
        )
        self.assertIn(
            'module_connect_voicetel',
            self.env['res.config.settings']._fields,
        )
        self.assertIn(
            'module_connect_portal',
            self.env['res.config.settings']._fields,
        )
        settings_view = self.env.ref('connect.res_config_settings_view_form_connect')
        self.assertEqual(settings_view.priority, 1000)
