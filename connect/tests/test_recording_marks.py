# -*- coding: utf-8 -*-
import base64
import io
import os
import tempfile
import wave
from unittest.mock import patch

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

    def test_redaction_reads_audio_held_only_by_the_storage_seam(self):
        recording = self.env['connect.recording'].with_context(skip_transcription=True).create({
            'status': 'completed', 'media_url': 'https://carrier.test/r.wav'})
        original = _tone()
        with tempfile.NamedTemporaryFile(delete=False, suffix='.wav') as media:
            media.write(original)
        with patch.object(type(recording), '_redaction_spans', autospec=True,
                          return_value=[(0, 500)]), \
                patch.object(type(recording), '_download_recording_audio',
                             return_value=media.name):
            recording._redact_stored_audio()
            self.assertTrue(recording._redaction_settled())
        self.assertFalse(os.path.exists(media.name))
        self.assertEqual(base64.b64decode(recording.recording_attachment),
                         silence_wav_spans(original, [(0, 500)]))

    def test_failed_seam_read_leaves_redaction_unsettled(self):
        recording = self.env['connect.recording'].with_context(skip_transcription=True).create({
            'status': 'completed', 'media_url': 'https://carrier.test/r.wav'})
        with patch.object(type(recording), '_redaction_spans', autospec=True,
                          return_value=[(0, 500)]), \
                patch.object(type(recording), '_download_recording_audio',
                             side_effect=ValueError('no https://u:p@carrier.test/r.wav?sig=1')):
            recording._redact_stored_audio()
            self.assertFalse(recording._redaction_settled())
        self.assertFalse(recording.recording_attachment)
        self.assertTrue(recording.redaction_note.startswith('Could not fetch audio'))
        self.assertNotIn('u:p', recording.redaction_note)

    def test_truncated_wav_leaves_redaction_unsettled(self):
        truncated = _tone()[:24]
        recording = self.env['connect.recording'].with_context(skip_transcription=True).create({
            'status': 'completed',
            'recording_attachment': base64.b64encode(truncated),
        })
        with patch.object(type(recording), '_redaction_spans', autospec=True,
                          return_value=[(0, 500)]):
            recording._redact_stored_audio()
            self.assertFalse(recording._redaction_settled())
        self.assertTrue(recording.redaction_note.startswith('Could not read wav'))
        self.assertEqual(base64.b64decode(recording.recording_attachment), truncated)

    def test_record_all_calls_overrides_a_user_opt_out(self):
        settings = self.env['connect.settings'].sudo()
        odoo_user = new_test_user(
            self.env, login='rec_all_user', groups='base.group_user')
        user = self.env['connect.user'].with_context(
            no_clear_cache=True, no_twilio_create=True).create({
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
            'module_connect_enqueue',
            self.env['res.config.settings']._fields,
        )
        settings_view = self.env.ref('connect.res_config_settings_view_form_connect')
        self.assertEqual(settings_view.priority, 1000)
