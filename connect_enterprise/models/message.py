import logging
import mimetypes
import time

from odoo import models, fields

from odoo.addons.connect.models.card_guard import mask_text
from odoo.addons.connect.models.carrier_copy import redact_urls

logger = logging.getLogger(__name__)

TRANSCRIBE_ATTEMPTS = 3
TRANSCRIBE_BACKOFF_SECONDS = 2


def _is_transient(error):
    """True for a rate limit or a server error, which a later attempt can clear."""
    status = getattr(error, 'status_code', None)
    return status == 429 or (isinstance(status, int) and status >= 500)


class ConnectMessage(models.Model):
    _inherit = 'connect.message'

    transcription_error = fields.Char(help='Why the voice message could not be transcribed.')

    def transcribe_voice_message(self, media):
        """Transcribe one audio media item of an inbound message.

        The item is read through core's media seam: the archived bytes when
        the row is stored, else the carrier fetch with the provider's trusted
        host and credentials. An inbound message is transcribed before its
        media row exists, so the carrier copy cannot have been deleted yet.
        A rate limit or server error is retried a bounded number of times;
        the last failure is stored in transcription_error.
        """
        result = {}
        try:
            client = self.env['connect.settings'].get_openai_client()
            if not client:
                result['transcription_error'] = 'OpenAI client not configured'
                return result

            # Use configurable model if openai_connect is installed, else default
            settings = self.env['connect.settings'].sudo().search([], limit=1)
            transcription_model = 'whisper-1'
            if hasattr(settings, 'get_transcription_model'):
                transcription_model = settings.get_transcription_model()

            content, content_type = media._fetch_carrier_bytes()
            extension = mimetypes.guess_extension(content_type or '') or '.mp3'
            for attempt in range(1, TRANSCRIBE_ATTEMPTS + 1):
                try:
                    transcript = client.audio.transcriptions.create(
                        model=transcription_model,
                        file=('voice-message' + extension, content),
                        response_format='verbose_json',
                        timestamp_granularities=["segment"],
                    )
                    break
                except Exception as error:
                    if attempt == TRANSCRIBE_ATTEMPTS or not _is_transient(error):
                        raise
                    time.sleep(TRANSCRIBE_BACKOFF_SECONDS * attempt)
            segments = ''
            for s in transcript.segments:
                segments += '{}\n'.format(s.text)
            body = segments.strip()
            if self.env['connect.recording']._card_guard_enabled():
                extra = self.env['connect.card.detector']._extra_detectors()
                body = mask_text(body, extra)[0]
            result['body'] = body
        except Exception as e:
            logger.exception('Transcribe error:')
            result['transcription_error'] = redact_urls(str(e))[:200]
        return result

    def get_receive_message_values(self, params):
        values = super().get_receive_message_values(params)
        if params.get('MessageType') == 'audio':
            # Transcribe Voice Message
            transcript_voice_message = self.env['connect.settings'].sudo().get_param('transcript_voice_message')
            openai_key = self.env['connect.settings'].sudo().get_param('openai_api_key')
            if transcript_voice_message and openai_key:
                audio = next((
                    command[2] for command in values.get('media_ids', [])
                    if (command[2].get('content_type') or '').startswith('audio/')), None)
                if audio:
                    media = self.env['connect.message.media'].sudo().new(audio)
                    values.update(self.transcribe_voice_message(media))
            elif transcript_voice_message and not openai_key:
                logger.warning('OpenAI key is not set! Transcription will not be available.')
        return values
