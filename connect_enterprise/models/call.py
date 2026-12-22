import logging
import os

from odoo import api, fields, models

from odoo.addons.connect.models.carrier_copy import redact_urls

logger = logging.getLogger(__name__)


class Call(models.Model):
    _inherit = 'connect.call'

    voicemail_transcript = fields.Text(help='Text transcript of the voicemail.')
    voicemail_transcription_error = fields.Char(help='Why the voicemail could not be transcribed.')

    @api.constrains('voicemail_url')
    def _auto_transcribe_voicemail(self):
        """Auto-transcribe voicemail when URL is set."""
        self.ensure_one()
        if not self.env['connect.settings'].sudo().get_param('openai_api_key'):
            logger.warning('OpenAI key is not set! Voicemail transcription will not be available.')
            return False
        if self.voicemail_url:
            self.transcribe_voicemail()
        else:
            logger.warning('Voicemail is not available yet!')

    def action_transcribe(self):
        """Extend to handle voicemail transcription and summary."""
        self.ensure_one()
        if not self.recording and self.voicemail_url:
            self.transcribe_voicemail()
            if self.voicemail_transcript:
                self._summarize_voicemail()
            return
        return super().action_transcribe()

    def _summarize_voicemail(self):
        """Generate summary for voicemail transcript using the recording summary pipeline."""
        client = self.env['connect.settings'].get_openai_client()
        if not client:
            return
        summary_prompt = self.env['connect.settings'].get_param('summary_prompt')
        recording = self.recording or self.env['connect.recording'].new({
            'call': self.id,
            'partner': self.partner.id,
            'caller_number': self.caller,
            'called_number': self.called,
            'called_user': self.answered_user.id,
        })
        result = recording.make_summary(
            client, summary_prompt, self.voicemail_transcript,
        )
        if result.get('summary'):
            self.summary = result['summary']
            logger.info("Generated voicemail summary for call %s", self.id)

    def transcribe_voicemail(self, openai_api_key=None):
        """Transcribe voicemail using centralized OpenAI client and configurable model."""
        result = {}
        temp_file_path = None
        try:
            client = self.env['connect.settings'].get_openai_client()
            if not client:
                result['voicemail_transcription_error'] = 'OpenAI client not configured'
                return

            # Use configurable model if openai_connect is installed, else default
            settings = self.env['connect.settings'].sudo().search([], limit=1)
            transcription_model = 'whisper-1'
            if hasattr(settings, 'get_transcription_model'):
                transcription_model = settings.get_transcription_model()

            # Storage-backend-aware download (core seam, overridden by e.g.
            # connect_s3): serves the stored copy even when the provider
            # original was already deleted.
            temp_file_path = self._download_voicemail_audio()
            if not temp_file_path:
                result['voicemail_transcription_error'] = 'Voicemail audio not available'
                return
            with open(temp_file_path, 'rb') as audio_file:
                transcript = client.audio.transcriptions.create(
                    model=transcription_model,
                    file=audio_file,
                    response_format='verbose_json',
                    timestamp_granularities=["segment"],
                )
            segments = ''
            for s in transcript.segments:
                segments += '{}\n'.format(s.text)
            result['voicemail_transcript'] = segments.strip()
            result['voicemail_transcription_error'] = False
        except Exception as e:
            logger.exception('Voicemail transcribe error for call %s: %s', self.id, e)
            result['voicemail_transcription_error'] = redact_urls(str(e))[:200]
        finally:
            if temp_file_path and os.path.exists(temp_file_path):
                os.remove(temp_file_path)
            self.write(result)
