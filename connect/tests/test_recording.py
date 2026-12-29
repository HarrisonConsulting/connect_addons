# -*- coding: utf-8 -*-
"""Tests for connect.recording model and transcription pipeline."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

from odoo.tests import tagged
from .common import ConnectTestCase, mute_extensions


@tagged('post_install', '-at_install')
class TestRecording(ConnectTestCase):
    """Test connect.recording CRUD and computed fields."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Recording = cls.env['connect.recording']

    def _create_recording(self, **kwargs):
        """Helper to create a recording with skip_transcription context."""
        vals = {
            'sid': kwargs.pop('sid', 'RE' + 'a' * 32),
            'call_sid': kwargs.pop('call_sid', 'CA' + 'b' * 32),
        }
        vals.update(kwargs)
        return self.Recording.with_context(skip_transcription=True).create(vals)

    def test_recording_create(self):
        """Test basic recording creation with required fields."""
        rec = self._create_recording()
        self.assertTrue(rec.id)
        self.assertEqual(rec.sid, 'RE' + 'a' * 32)
        self.assertEqual(rec.call_sid, 'CA' + 'b' * 32)

    def test_duration_human_format(self):
        """Test duration_human: 125 seconds formats as 02:05."""
        rec = self._create_recording(duration=125)
        self.assertEqual(rec.duration_human, '02:05')

    def test_duration_human_zero(self):
        """Test duration_human: 0 seconds formats as 00:00."""
        rec = self._create_recording(duration=0)
        self.assertEqual(rec.duration_human, '00:00')

    def test_recording_widget_with_media_url(self):
        """Test recording_widget generates an <audio> tag when media_url is set.

        proxy_recordings defaults to True, so the widget uses a proxied URL
        (/connect/recording/<id>) instead of the direct media_url.
        """
        rec = self._create_recording(media_url='https://example.com/audio.mp3')
        self.assertIn('<audio', rec.recording_widget)
        self.assertIn('/connect/recording/%s' % rec.id, rec.recording_widget)

    def test_recording_widget_without_media_url(self):
        """Test recording_widget returns empty string without media_url."""
        rec = self._create_recording()
        self.assertEqual(rec.recording_widget, '')


@tagged('post_install', '-at_install')
class TestRecordingTranscription(ConnectTestCase):
    """Test the transcription pipeline with mocked external services."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Recording = cls.env['connect.recording']

    def _create_recording(self, **kwargs):
        vals = {
            'sid': kwargs.pop('sid', 'RE' + 't' * 32),
            'call_sid': kwargs.pop('call_sid', 'CA' + 'u' * 32),
        }
        vals.update(kwargs)
        return self.Recording.with_context(skip_transcription=True).create(vals)

    def test_transcribe_recording_no_media_url(self):
        """Transcription sets error when media_url is missing."""
        rec = self._create_recording()
        self.assertFalse(rec.media_url)

        rec.transcribe_recording('fake-key', 'Summarize this call.')
        self.assertIn('not a trusted provider host', rec.transcription_error)
        self.assertFalse(rec.transcript)

    def test_transcribe_recording_file_too_large(self):
        """Transcription sets error when downloaded file exceeds 26MB."""
        self.skipTest(
            'connect enforces no transcription size limit; an extension that '
            'overrides transcribe_recording may split oversize audio itself.')
        rec = self._create_recording(media_url='https://example.com/large.mp3')

        # Mock _download_recording_audio to return a temp file path
        # Mock os.path.getsize to return >26MB
        with patch.object(
            rec.__class__, '_download_recording_audio',
            return_value='/tmp/fake_large_audio.mp3'
        ), patch('os.path.getsize', return_value=27_000_000), \
                patch('os.path.exists', return_value=True), \
                patch('os.remove'):
            rec.transcribe_recording('fake-key', 'Summarize this call.')

        self.assertIn('size limit', rec.transcription_error)
        self.assertFalse(rec.transcript)

    @contextmanager
    def _speech_service(self, **create):
        """A speech and summary service, and audio bytes, that need no network."""
        client = MagicMock()
        client.audio.transcriptions.create = MagicMock(**create)
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='Test call summary.'))], usage=None)
        with patch.object(type(self.env['connect.settings']), 'get_openai_client', return_value=client), \
                patch.object(self.Recording.__class__, '_fetch_media_to',
                             lambda _recording, media: media.write(b'audio')):
            yield client

    def test_transcribe_recording_success(self):
        """Full transcription pipeline: download, transcribe, summarize."""
        rec = self._create_recording(media_url='https://example.com/audio.mp3')
        said = 'Hello, this is a test of the call recording pipeline.'
        answer = SimpleNamespace(
            segments=[SimpleNamespace(text=said, start=0.0, end=4.0)], words=[], text=said, duration=4.0)

        with self._speech_service(return_value=answer):
            rec.transcribe_recording('fake-key', 'Summarize the call.')

        self.assertIn(said, rec.transcript)
        # summary is an Html field; Odoo wraps plain text in <p> tags
        self.assertIn('Test call summary.', str(rec.summary))
        self.assertFalse(rec.transcription_error)

    @mute_extensions('connect', 'connect.recording', 'transcribe_recording',
                     also=('odoo.addons.connect.models.recording',))
    def test_transcribe_recording_api_error(self):
        """Transcription error from OpenAI is captured, not raised."""
        rec = self._create_recording(media_url='https://example.com/audio.mp3')

        with self._speech_service(side_effect=ValueError('audio format not supported')):
            rec.transcribe_recording('fake-key', 'Summarize.')

        self.assertIn('audio format not supported', rec.transcription_error)
        self.assertFalse(rec.transcript)

    def test_make_summary_uses_completion_model_hook(self):
        """Summaries ask for the model _get_completion_model returns.

        An extension overrides the hook with its configured summary model;
        reading the legacy selection instead sent a model name the gateway
        does not serve.
        """
        rec = self._create_recording()
        mock_openai = MagicMock()
        mock_choice = MagicMock()
        mock_choice.message.content = 'Summary.'
        mock_openai.chat.completions.create.return_value = MagicMock(
            choices=[mock_choice], usage=MagicMock())

        with patch.object(type(rec), '_get_completion_model',
                          return_value='provider/summary-model'):
            rec.make_summary(mock_openai, 'Summarize: {transcript}', 'Hello.')

        call_args = mock_openai.chat.completions.create.call_args
        self.assertEqual(call_args.kwargs['model'], 'provider/summary-model')

    def test_make_summary_sends_the_prompt_and_the_transcript(self):
        """A prompt that does not place the transcript is followed by it."""
        rec = self._create_recording()

        mock_openai = MagicMock()
        mock_choice = MagicMock()
        mock_choice.message.content = 'Call summary.'
        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_response.usage = MagicMock()
        mock_openai.chat.completions.create.return_value = mock_response

        result = rec.make_summary(
            mock_openai,
            'Please summarize the following call.',
            'Hello, how are you?'
        )

        self.assertEqual(result['summary'], 'Call summary.')
        call_args = mock_openai.chat.completions.create.call_args
        messages = call_args.kwargs.get('messages', call_args[1].get('messages', []))
        self.assertEqual([message['content'] for message in messages],
                         ['Please summarize the following call.', 'Hello, how are you?'])

    def _summary_request(self, recording, prompt, transcript):
        """The contents of the messages a summary sends."""
        client = MagicMock()
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='Summary.'))], usage=None)
        self.assertEqual(recording.make_summary(client, prompt, transcript), {'summary': 'Summary.'})
        return [message['content'] for message in client.chat.completions.create.call_args.kwargs['messages']]

    def test_a_prompt_that_places_the_transcript_sends_it_once(self):
        call = self._create_test_call(
            direction='incoming', partner=self.partner_1.id, caller='+15551234567', called='+15559876543')
        rec = self._create_recording(
            call=call.id, caller_number='+15551234567', called_number='+15559876543')
        sent = self._summary_request(
            rec, '{number_name} is {number_description}. The {direction} call from {caller_name} '
                 '({caller_number}) to {called_name} ({called_number}):\n{transcript}',
            'Please say {caller_name} aloud.')
        self.assertEqual(sent, [
            '+15559876543 is our phone number. The incoming call from %s (+15551234567) to +15559876543 '
            '(+15559876543):\nPlease say {caller_name} aloud.' % self.partner_1.display_name])

    def test_the_contact_of_an_outgoing_call_is_the_one_called(self):
        call = self._create_test_call(
            direction='outgoing', partner=self.partner_1.id, caller='+15559876543', called='+15551234567')
        rec = self._create_recording(call=call.id)
        sent = self._summary_request(rec, '{number_name}: {caller_name} to {called_name}', 'Hello.')
        self.assertEqual(sent, ['+15559876543: +15559876543 to %s' % self.partner_1.display_name, 'Hello.'])

    def test_a_placeholder_without_a_value_leaves_no_braces(self):
        prompt = 'A {direction} call from {caller_name} {foo}{ call.partner }to {called_number} {} {"json": 1} {'
        self.assertEqual(
            self._summary_request(self.Recording, prompt, 'Hello.'),
            ['A unknown call from Unknown Caller to unknown number {} {"json": 1} {', 'Hello.'])
        self.assertEqual(self._summary_request(self.Recording, False, 'Hello.'), ['', 'Hello.'])
        self.assertEqual(
            self._summary_request(self.Recording, '{"by": {{direction}}} {{ transcript }} {transcript}', 'Hello.'),
            ['{"by": unknown} Hello. '])

    def test_a_card_number_is_masked_before_it_enters_the_prompt(self):
        self.env['connect.settings'].sudo().set_param('card_guard', True)
        said = 'My card number is 4111 1111 1111 1111.'
        recording = self._create_recording()
        for prompt in ('Summarize: {transcript}', 'Summarize.'):
            with self.subTest(prompt=prompt):
                sent = ' '.join(self._summary_request(recording, prompt, said))
                self.assertIn('My card number is', sent)
                self.assertNotIn('4111', sent)

    def test_make_summary_needs_no_recording(self):
        """Voicemail summaries may call make_summary() without a recording row."""
        mock_openai = MagicMock()
        mock_choice = MagicMock()
        mock_choice.message.content = 'Generic summary.'
        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_response.usage = MagicMock()
        mock_openai.chat.completions.create.return_value = mock_response

        result = self.Recording.make_summary(
            mock_openai,
            'Summarize this voicemail.',
            'Please call me back.'
        )

        self.assertEqual(result['summary'], 'Generic summary.')
        call_args = mock_openai.chat.completions.create.call_args
        messages = call_args.kwargs.get('messages', call_args[1].get('messages', []))
        self.assertEqual([message['content'] for message in messages],
                         ['Summarize this voicemail.', 'Please call me back.'])
