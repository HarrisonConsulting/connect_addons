# -*- coding: utf-8 -*-
"""Card data spoken into a voicemail. The card number is a published test number."""
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from odoo.tests import TransactionCase, tagged

LOGGER = 'odoo.addons.connect.models.recording'


@tagged('post_install', '-at_install')
class TestCardGuardVoicemail(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env['connect.settings'].sudo().set_param('card_guard', True)
        client = MagicMock()
        client.audio.transcriptions.with_raw_response.create.return_value = SimpleNamespace(
            headers={}, parse=lambda: SimpleNamespace(
                segments=[SimpleNamespace(text='my card is 4111 1111 1111 1111')]))
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content='Card 4111 1111 1111 1111.'))],
            usage=None)
        self.client = client
        self.startPatcher(patch.object(
            type(self.env['connect.settings']), 'get_openai_client', autospec=True,
            return_value=client))
        audio = self.startPatcher(patch.object(
            type(self.env['connect.call']), '_download_voicemail_audio', autospec=True))
        audio.side_effect = lambda call: self._audio_file()
        self.call = self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'no-answer',
            'caller': '+15551234567', 'called': '+15559876543'})

    def _audio_file(self):
        with NamedTemporaryFile(delete=False, suffix='.wav') as media:
            media.write(b'RIFF')
        return media.name

    def test_the_transcript_and_summary_are_masked_and_the_call_is_marked(self):
        with self.assertLogs(LOGGER, 'WARNING'):
            self.call.transcribe_voicemail()
        self.assertEqual(self.call.voicemail_transcript, 'my card is [card ending 1111]')
        self.assertTrue(self.call.voicemail_card_data)
        self.call._summarize_voicemail()
        sent = str(self.client.chat.completions.create.call_args.kwargs['messages'])
        self.assertIn('[card ending 1111]', sent)
        self.assertNotIn('4111', sent)
        self.assertNotIn('4111', str(self.call.summary))
