# -*- coding: utf-8 -*-
"""Card data through transcription, silencing and later text writes."""
import base64
import io
import re
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.tests import TransactionCase, tagged

from markupsafe import Markup

from odoo.addons.connect.models.card_guard import WITHHELD, mask_html

LOGGER = 'odoo.addons.connect.models.recording'
CARD = ['my', 'card', 'number', 'is', '4111', '1111', '1111', '1111', 'thank', 'you']


def _wav(seconds=12):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(b'\x11\x11' * 8000 * seconds)
    return buffer.getvalue()


def _frames(payload):
    with wave.open(io.BytesIO(payload), 'rb') as reader:
        return reader.getnframes(), reader.readframes(reader.getnframes())


def _response(words=CARD, word_times=True, segment_times=True):
    """One word a second from the second second on."""
    segment = SimpleNamespace(
        text=' '.join(words), start=1.0 if segment_times else None,
        end=1.0 + len(words) if segment_times else None)
    return SimpleNamespace(
        words=[SimpleNamespace(word=word, start=1.0 + index, end=1.8 + index)
               for index, word in enumerate(words)] if word_times else [],
        segments=[segment], duration=12.0, text=segment.text)


@tagged('post_install', '-at_install')
class TestCardGuardRecording(TransactionCase):

    def setUp(self):
        super().setUp()
        self.startPatcher(patch.object(
            type(self.env['ir.cron']), '_commit_progress', autospec=True, return_value=60.0))
        self.settings = self.env['connect.settings'].sudo()
        self.settings.set_param('card_guard', True)
        self.settings.set_param('transcript_calls', False)
        self.settings.set_param('card_guard_scan_all', True)
        self.settings.set_param('redaction_fill', 'tone')
        self.client = MagicMock()
        self.client.audio.transcriptions.create.return_value = _response()
        self.client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content='The caller gave card 4111 1111 1111 1111.'))],
            usage=None)
        self.startPatcher(patch.object(
            type(self.env['connect.settings']), 'get_openai_client', autospec=True,
            return_value=self.client))

    def _recording(self, **values):
        values.setdefault('status', 'completed')
        values.setdefault('recording_attachment', base64.b64encode(_wav()))
        values.setdefault('recording_filename', 'r.wav')
        return self.env['connect.recording'].with_context(skip_transcription=True).create(values)

    def _call(self):
        return self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'completed',
            'caller': '+15551234567', 'called': '+15559876543'})

    def _transcribe(self, recording):
        recording.transcribe_recording('key', 'Summarize.')

    def _assert_clean_text(self, *values):
        for value in values:
            text = re.sub(r'\[[^\]]*\]|\d{1,2}:\d{2}:\d{2}', '|', str(value or ''))
            self.assertNotRegex(re.sub(r'(?<=\d)[ -]+(?=\d)', '', text), r'\d{5}|4111')
            self.assertNotIn('one one', text)

    def test_only_masked_text_is_summarized_and_stored(self):
        call = self._call()
        recording = self._recording(call=call.id)
        self._transcribe(recording)
        sent = self.client.chat.completions.create.call_args.kwargs['messages'][1]['content']
        self._assert_clean_text(sent, recording.transcript, recording.summary,
                                call.transcript, call.summary)
        self.assertIn('[card ending 1111]', recording.transcript)
        self.assertEqual(recording.card_scan_state, 'found')
        self.assertEqual(recording.redaction_state, 'pending')
        self.assertEqual(recording.card_span_ids.mapped('reason'), ['pan'])
        self.assertEqual(recording.card_span_ids.placed_by, 'word')

    def test_the_cron_fills_the_spans_and_nothing_else(self):
        recording = self._recording()
        self._transcribe(recording)
        span = recording.card_span_ids
        original_count, original = _frames(base64.b64decode(recording.recording_attachment))
        recording._redact_stored_audio()
        self.assertEqual(recording.redaction_state, 'silenced')
        self.assertEqual(recording.redaction_note, 'Silenced 1 stretch: card number.')
        silenced = base64.b64decode(recording.recording_attachment)
        count, frames = _frames(silenced)
        self.assertEqual(count, original_count)
        start, end = span.start_ms * 16, min(span.end_ms * 16, len(original))
        self.assertEqual(frames[:start], original[:start])
        self.assertEqual(frames[end:], original[end:])
        self.assertNotEqual(frames[start:end], original[start:end])
        recording._redact_stored_audio()
        self.assertEqual(base64.b64decode(recording.recording_attachment), silenced)

    def test_scan_only_keeps_spans_and_no_transcript(self):
        recording = self._recording()
        recording._process_pending_transcription()
        self.assertFalse(recording.transcript)
        self.assertFalse(recording.summary)
        self.assertEqual(recording.card_scan_state, 'found')
        self.assertEqual(recording.redaction_state, 'pending')
        self.client.chat.completions.create.assert_not_called()

    def test_create_queues_a_recording_for_the_scan(self):
        recording = self.env['connect.recording'].create({'status': 'completed'})
        self.assertTrue(recording.transcription_pending)

    def test_segment_times_give_a_segment_span(self):
        self.client.audio.transcriptions.create.return_value = _response(word_times=False)
        recording = self._recording()
        self._transcribe(recording)
        self.assertEqual(recording.card_span_ids.placed_by, 'segment')
        self._assert_clean_text(recording.transcript)

    def test_no_times_is_unplaced_and_never_claims_silenced(self):
        self.client.audio.transcriptions.create.return_value = _response(
            word_times=False, segment_times=False)
        recording = self._recording()
        self._transcribe(recording)
        self.assertEqual(recording.card_scan_state, 'unplaced')
        self.assertEqual(recording.redaction_state, 'failed')
        recording._redact_stored_audio()
        self.assertEqual(recording.redaction_state, 'failed')
        self.assertIn('not placed in audio', recording.redaction_note)
        self._assert_clean_text(recording.transcript)

    def test_words_inside_a_pause_never_reach_the_transcript(self):
        call = self._call()
        recording = self._recording(call=call.id, start_time=fields.Datetime.now())
        self.env['connect.recording.mark'].create({
            'call': call.id, 'kind': 'stop', 'occurred_at': fields.Datetime.add(
                recording.start_time, seconds=4)})
        self._transcribe(recording)
        self.assertIn('my card number', recording.transcript)
        self._assert_clean_text(recording.transcript)
        self.assertNotIn('card ending', recording.transcript)

    def test_a_detector_failure_withholds_the_text_and_stays_queued(self):
        recording = self._recording()
        with patch('odoo.addons.connect.models.recording.scan',
                   side_effect=RuntimeError('4111')), \
                self.assertLogs(LOGGER, 'WARNING') as logs:
            self._transcribe(recording)
        self.assertNotIn('4111', ''.join(logs.output))
        self.assertEqual(recording.transcript, WITHHELD)
        self.assertEqual(recording.card_scan_state, 'error')
        self.assertTrue(recording.transcription_pending)
        self.assertFalse(recording.summary)

    def test_a_direct_write_is_masked_and_flagged(self):
        recording = self._recording()
        with self.assertLogs(LOGGER, 'WARNING') as logs:
            recording.write({'transcript': 'card 4111 1111 1111 1111'})
        self.assertNotIn('4111', ''.join(logs.output))
        self.assertEqual(recording.transcript, 'card [card ending 1111]')
        self.assertEqual(recording.card_span_ids.origin, 'backstop')
        self.assertEqual(recording.redaction_state, 'failed')

    def test_update_transcript_is_masked(self):
        call = self._call()
        recording = self._recording(call=call.id)
        with self.assertLogs(LOGGER, 'WARNING'):
            recording.update_transcript({
                'transcript': 'my card number is 4111 1111 1111 1111 thank you very much',
                'summary': 'Card 4111111111111111.'})
        self._assert_clean_text(recording.transcript, recording.summary,
                                call.transcript, call.summary)
        self.assertEqual(recording.card_scan_state, 'unplaced')

    def test_a_call_write_is_masked(self):
        call = self._call()
        with self.assertLogs(LOGGER, 'WARNING'):
            call.write({'transcript': 'card 4111 1111 1111 1111'})
        self.assertEqual(call.transcript, 'card [card ending 1111]')

    def test_the_guard_can_be_turned_off(self):
        self.settings.set_param('card_guard', False)
        recording = self._recording()
        recording.write({'transcript': 'card 4111 1111 1111 1111'})
        self.assertIn('4111', recording.transcript)

    def test_a_second_number_written_later_is_unplaced(self):
        recording = self._recording()
        self._transcribe(recording)
        with self.assertLogs(LOGGER, 'WARNING'):
            recording.write({'transcript': 'card 5555 5555 5555 4444'})
        self.assertEqual(recording.card_scan_state, 'unplaced')
        self.assertIn('unplaced', recording.card_span_ids.mapped('reason'))

    def test_dismissing_unplaced_card_data_ends_the_retries(self):
        recording = self._recording()
        with self.assertLogs(LOGGER, 'WARNING'):
            recording.write({'transcript': 'card 4111 1111 1111 1111'})
        self.assertEqual(recording.redaction_state, 'failed')
        recording.with_user(self.env.ref('base.user_admin')).action_clear_unplaced_card_data()
        self.assertFalse(recording.card_span_ids)
        self.assertEqual(recording.card_scan_state, 'found')
        self.assertEqual(recording.redaction_state, 'none')

    def test_a_provider_failure_is_retried_then_left_in_error(self):
        self.client.audio.transcriptions.create.side_effect = RuntimeError('too large')
        recording = self._recording()
        for attempt in range(1, 6):
            with self.assertLogs(LOGGER, 'WARNING'):
                recording._scan_for_card_data()
            self.assertEqual(recording.card_scan_state, 'error')
            self.assertEqual(recording.card_check_attempts, attempt)
            self.assertEqual(recording.transcription_pending, attempt < 5)

    def test_a_failed_transcription_is_not_left_unscanned(self):
        self.client.audio.transcriptions.create.side_effect = RuntimeError('unavailable')
        recording = self._recording()
        with self.assertLogs(LOGGER, 'WARNING'):
            self._transcribe(recording)
        self.assertEqual(recording.card_scan_state, 'error')
        self.assertTrue(recording.transcription_pending)

    def test_text_the_backstop_withholds_is_queued_again(self):
        recording = self._recording()
        with patch('odoo.addons.connect.models.recording.mask_text',
                   side_effect=RuntimeError('4111')), \
                self.assertLogs(LOGGER, 'WARNING'):
            recording.write({'transcript': 'card 4111 1111 1111 1111'})
        self.assertEqual(recording.transcript, WITHHELD)
        self.assertEqual(recording.card_scan_state, 'error')
        self.assertTrue(recording.transcription_pending)

    def test_the_cron_skip_for_marks_does_not_use_up_the_batch(self):
        call = self._call()
        held = self._recording(call=call.id, start_time=fields.Datetime.now())
        self.env['connect.recording.mark'].create({
            'call': call.id, 'kind': 'stop', 'occurred_at': held.start_time})
        other = self._recording(call=self._call().id)
        (held + other).write({'transcription_pending': True})
        held.with_context(recording_redaction=True).write({'redaction_state': 'pending'})
        self.env['connect.recording'].search([
            ('id', 'not in', (held + other).ids)]).write({'transcription_pending': False})
        with patch.object(self.env.cr, 'commit'):
            self.env['connect.recording']._cron_transcribe_recordings(limit=1)
        self.assertTrue(held.transcription_pending)
        self.assertFalse(other.transcription_pending)

    def test_a_voicemail_write_marks_the_call(self):
        call = self._call()
        with self.assertLogs(LOGGER, 'WARNING'):
            vals = call._guard_card_text(
                {'voicemail_transcript': 'card 4111 1111 1111 1111'}, 'test')
        self.assertTrue(vals['voicemail_card_data'])
        self.assertEqual(vals['voicemail_transcript'], 'card [card ending 1111]')

    def test_other_providers_speech_fields_are_masked(self):
        with self.assertLogs(LOGGER, 'WARNING'):
            vals, hits = self.env['connect.recording']._mask_card_fields({
                'elevenlabs_transcript': 'user: card 4111 1111 1111 1111',
                'elevenlabs_summary': 'Card 4111111111111111.'}, 'test')
        self.assertEqual(sorted(hits), ['elevenlabs_summary', 'elevenlabs_transcript'])
        self._assert_clean_text(*vals.values())

    def test_markup_stays_markup(self):
        masked = mask_html(Markup('<p>card 4111 1111 1111 1111</p>'))[0]
        self.assertIsInstance(masked, Markup)
        self.assertEqual(masked, '<p>card [card ending 1111]</p>')
