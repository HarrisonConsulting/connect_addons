# -*- coding: utf-8 -*
from odoo import fields, models


class Settings(models.Model):
    _inherit = 'connect.settings'

    transcription_rules = fields.One2many('connect.transcription_rule', 'settings',
        help='Rules that choose which calls are transcribed.')
    transcript_voice_message = fields.Boolean(default=True,
        help='Transcribe voice messages when they arrive.')
    chatter_ai_completion = fields.Boolean(default=False, string='AI Completion',
        help='Enable AI-powered message completion in chatter and Discuss')
    chatter_message_generate_prompt = fields.Text(
        default='Continue the conversation naturally!', string='Message Generate Prompt',
        help='Instruction given to the AI model when it drafts a chatter message.')

    def compute_sip_uri(self, user):
        uri = super().compute_sip_uri(user)
        if user.connect_user.auto_answer_header:
            uri = f'{uri}?{user.connect_user.auto_answer_header}'
        return uri