# -*- coding: utf-8 -*-
"""Voice messages are transcribed from the media item the carrier announced."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from odoo.tests import TransactionCase, tagged

from odoo.addons.connect.models.card_guard import Hit

AUDIO = b'ID3 voice-message-bytes'
URL = 'https://api.twilio.com/2010-04-01/Accounts/AC1/Messages/MM1/Media/ME1'


@tagged('post_install', '-at_install')
class TestVoiceMessageTranscription(TransactionCase):

    def setUp(self):
        super().setUp()
        settings = self.env['connect.settings'].sudo()
        settings.set_param('transcript_voice_message', True)
        settings.set_param('openai_api_key', 'sk-test')
        self.openai = MagicMock()
        self.openai.audio.transcriptions.create.return_value = SimpleNamespace(
            segments=[SimpleNamespace(text='hello'), SimpleNamespace(text='there')])
        self.startPatcher(patch.object(
            type(settings), 'get_openai_client', return_value=self.openai))
        self.fetch = self.startPatcher(patch.object(
            type(self.env['connect.message.media']), '_fetch_carrier_bytes',
            autospec=True, return_value=(AUDIO, 'audio/mpeg')))

    def _params(self, **extra):
        params = {
            'MessageType': 'audio', 'NumMedia': '1',
            'MediaUrl0': URL, 'MediaContentType0': 'audio/ogg',
        }
        params.update(extra)
        return params

    def test_audio_item_is_transcribed_through_the_media_seam(self):
        with patch.object(
                type(self.env['connect.settings']), '_is_trusted_media_url',
                return_value=True):
            values = self.env['connect.message'].get_receive_message_values(self._params())
        self.assertEqual(values['body'], 'hello\nthere')
        self.assertEqual(self.fetch.call_count, 1)
        sent = self.openai.audio.transcriptions.create.call_args.kwargs['file']
        self.assertEqual(sent[1], AUDIO)

    def test_transcribed_body_passes_through_the_extra_detectors(self):
        self.env['connect.settings'].sudo().set_param('card_guard', True)

        def there(tokens):
            return [Hit('cvc', i, i, 'low') for i, token in enumerate(tokens)
                    if token.text == 'there']

        with patch.object(
                type(self.env['connect.card.detector']), '_extra_detectors',
                lambda self: [there]):
            values = self._receive()
        self.assertNotIn('there', values['body'])

    def test_message_without_audio_media_is_not_transcribed(self):
        with patch.object(
                type(self.env['connect.settings']), '_is_trusted_media_url',
                return_value=True):
            values = self.env['connect.message'].get_receive_message_values(
                self._params(MediaContentType0='image/png'))
        self.assertNotIn('transcription_error', values)
        self.openai.audio.transcriptions.create.assert_not_called()

    def test_untrusted_media_host_is_never_fetched(self):
        values = self.env['connect.message'].get_receive_message_values(
            self._params(MediaUrl0='https://evil.example.com/a.mp3'))
        self.assertFalse(values['media_ids'])
        self.fetch.assert_not_called()

    def _transient(self, status):
        error = Exception('upstream {}'.format(status))
        error.status_code = status
        return error

    def _receive(self):
        with patch.object(
                type(self.env['connect.settings']), '_is_trusted_media_url',
                return_value=True), patch('time.sleep'):
            return self.env['connect.message'].get_receive_message_values(self._params())

    def test_rate_limit_is_retried_then_succeeds(self):
        ok = self.openai.audio.transcriptions.create.return_value
        self.openai.audio.transcriptions.create.side_effect = [self._transient(429), ok]
        values = self._receive()
        self.assertEqual(values['body'], 'hello\nthere')
        self.assertEqual(self.openai.audio.transcriptions.create.call_count, 2)

    def test_persistent_server_error_stores_the_error_after_bounded_attempts(self):
        self.openai.audio.transcriptions.create.side_effect = self._transient(503)
        values = self._receive()
        self.assertEqual(self.openai.audio.transcriptions.create.call_count, 3)
        self.assertIn('503', values['transcription_error'])
        self.assertFalse(values.get('body'))

    def test_client_error_is_not_retried(self):
        self.openai.audio.transcriptions.create.side_effect = self._transient(400)
        values = self._receive()
        self.assertEqual(self.openai.audio.transcriptions.create.call_count, 1)
        self.assertIn('400', values['transcription_error'])
