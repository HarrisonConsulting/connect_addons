from odoo import models, api
from odoo.addons.connect.models.settings import debug


class Recording(models.Model):
    _inherit = 'connect.recording'

    def get_transcript(self, fail_silently=False):
        self.ensure_one()
        # First check if the call matches the transcription rules.
        if fail_silently and not self.env['connect.transcription_rule'].sudo().check_rules(
                self.call.caller, self.call.called):
            debug(self, 'No transcription rules matched.')
            return False
        return super().get_transcript(fail_silently)

    def transcribe_recording(self, openai_api_key, summary_prompt):
        # Check users summary prompt
        if self.caller_user and self.caller_user.connect_user and self.caller_user.connect_user.summary_prompt:
            summary_prompt = self.caller_user.connect_user.summary_prompt
        elif self.called_user and self.called_user.connect_user and self.called_user.connect_user.summary_prompt:
            summary_prompt = self.called_user.connect_user.summary_prompt
        return super().transcribe_recording(openai_api_key, summary_prompt)
