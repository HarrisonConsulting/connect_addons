# -*- coding: utf-8 -*-
import io
import logging

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.addons.connect.models.carrier_copy import redact_urls
from odoo.addons.connect.models.media_fetch import RECORDING_MAX_BYTES, fetch_trusted_media
from odoo.addons.connect.models.media_html import audio_player
from odoo.addons.connect.tools.job import write_result

logger = logging.getLogger(__name__)


class Recording(models.Model):
    _inherit = 'connect.recording'

    elevenlabs_transcript = fields.Text(readonly=True,
        help='Transcript ElevenLabs returned for the conversation.')
    elevenlabs_summary = fields.Text(readonly=True, help='Summary ElevenLabs wrote of the conversation.')
    elevenlabs_media_file = fields.Binary(help='Audio of the conversation downloaded from ElevenLabs.')
    list_summary = fields.Html(compute='_compute_list_summary', string='List Summary',
        help='Short summary shown in the recordings list.')
    elevenlabs_recording_widget = fields.Html(compute='_elevenlabs_recording_widget',
                                              sanitize=False, help='Player for the conversation audio.')

    def _elevenlabs_recording_widget(self):
        for rec in self:
            rec.elevenlabs_recording_widget = audio_player(
                '/web/content?model=connect.recording&id={}'
                '&filename=elevenlabs_recording.mp3&field=elevenlabs_media_file'
                '&filename_field=recording_filename&download=True'.format(rec.id))

    @api.depends('summary', 'elevenlabs_summary')
    def _compute_list_summary(self):
        """Compute list_summary by prioritizing elevenlabs_summary over summary"""
        for rec in self:
            if rec.elevenlabs_summary:
                rec.list_summary = rec.elevenlabs_summary
            else:
                rec.list_summary = rec.summary or ''

    def _get_list_view_summary(self):
        for rec in self:
            if rec.elevenlabs_summary:
                rec.list_view_summary = rec.elevenlabs_summary
            else:
                rec.list_view_summary = rec.summary

    def transcribe_recording(self, openai_api_key, summary_prompt):
        transcript_provider = self.env['connect.settings'].sudo().get_param('transcript_provider')
        if transcript_provider == 'elevenlabs':
            client = self.env['connect.settings'].get_elevenlabs_client()

            try:
                content, _content_type = fetch_trusted_media(
                    self.env['connect.settings'].sudo(), self.media_url,
                    max_bytes=RECORDING_MAX_BYTES)
            except (UserError, ValueError) as error:
                reason = redact_urls(str(error))
                logger.warning('Recording %s not fetched for transcription: %s', self.id, reason)
                write_result(self.env, lambda: self.write({'transcription_error': reason}))
                return
            audio_file = io.BytesIO(content)

            logger.info('Transcribe with Elevenlabs provider!')
            result = {'transcription_error': False}
            try:
                response = client.speech_to_text.convert(
                    file=audio_file,
                    model_id="scribe_v1",  # Model to use, for now only "scribe_v1" is supported
                    diarize=True,  # Whether to annotate who is speaking
                    tag_audio_events=False,  # Tag audio events like laughter, applause, etc.
                )
                result['transcript'] = response.text if response.text else ""
                # Make a summary
                openai_client = self.env['connect.settings'].get_openai_client()
                result.update(self.make_summary(openai_client, summary_prompt, result['transcript']))
            except Exception as e:
                # The exception type only: its message may quote the text.
                logger.error('Transcribe error on recording %s: %s', self.id, type(e).__name__)
                result['transcription_error'] = type(e).__name__

            def store():
                if self.exists() and self._takes_transcript():
                    self.write(result)

            write_result(self.env, store)
        else:
            return super().transcribe_recording(openai_api_key, summary_prompt)
