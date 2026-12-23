import logging
import os

from odoo import api, fields, models

from odoo.addons.connect.models.recording import MAX_TRANSCRIPTION_ATTEMPTS
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import identity_exact

logger = logging.getLogger(__name__)


class Call(models.Model):
    _inherit = 'connect.call'

    voicemail_transcript = fields.Text(help='Text transcript of the voicemail.')
    voicemail_transcription_error = fields.Char(help='Why the voicemail could not be transcribed.')

    @api.constrains('voicemail_url')
    def _auto_transcribe_voicemail(self):
        """Queue the transcription of each new voicemail."""
        calls = self.filtered('voicemail_url')
        if not calls:
            return
        if not self.env['connect.settings'].sudo().get_param('openai_api_key'):
            logger.warning('OpenAI key is not set! Voicemail transcription will not be available.')
            return
        for call in calls:
            call.sudo().with_delay(
                max_retries=MAX_TRANSCRIPTION_ATTEMPTS, identity_key=identity_exact,
                description='Transcribe voicemail of call {}'.format(call.id),
            )._transcribe_voicemail_job()

    def _transcribe_voicemail_job(self):
        """Transcribe a queued voicemail, trying a transient failure again.

        The last attempt, like a run outside the queue, records the failure on
        the call.
        """
        call = self.sudo().exists()
        if not call.voicemail_url:
            return
        job = self.env['queue.job'].sudo().search(
            [('uuid', '=', self.env.context.get('job_uuid'))], limit=1)
        attempts = job.retry
        retry = bool(job) and attempts + 1 < job.max_retries
        try:
            call.transcribe_voicemail(retry_transient=retry)
        except Exception as error:
            recording = self.env['connect.recording']
            if not (retry and recording._is_transient_error(error)):
                raise
            raise RetryableJobError(
                'Voicemail transcription of call {} met {}'.format(call.id, type(error).__name__),
                seconds=recording._transcription_retry_delay(attempts)) from error

    def action_transcribe(self):
        """Extend to handle voicemail transcription and summary."""
        self.ensure_one()
        if self.voicemail_url and (not self.recording or self.voicemail_transcription_error):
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

    def transcribe_voicemail(self, openai_api_key=None, retry_transient=False):
        """Transcribe voicemail using centralized OpenAI client and configurable model.

        With retry_transient, a transient service failure is raised and nothing
        is stored.
        """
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
            if retry_transient and self.env['connect.recording']._is_transient_error(e):
                raise
            result['voicemail_transcription_error'] = self.voicemail_recording_id._analysis_error(
                'Voicemail transcription', e)
        finally:
            if temp_file_path and os.path.exists(temp_file_path):
                os.remove(temp_file_path)
            self.write(result)
