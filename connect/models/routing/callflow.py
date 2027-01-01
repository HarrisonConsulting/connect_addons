# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models

from ..settings import debug
from .languages import TTS_LANGUAGES

logger = logging.getLogger(__name__)


class ConnectCallflowMixin(models.AbstractModel):
    """An interactive voice menu.

    A provider model adds the `exten` and `choices` links, the address its
    carrier posts the caller's choice to (`gather_action_url`), and the
    `render()` that speaks the menu in its own markup.
    """
    _name = 'connect.callflow.mixin'
    _description = 'Connect Call Flow'

    name = fields.Char(required=True, help='Name the call flow is listed under.')
    language = fields.Selection(
        selection=lambda self: self._get_language_selection(),
        default='en-US',
        required=True,
        string='Language',
        help='Language the prompts are spoken in.',
    )
    voice = fields.Char(required=True, default='Woman', help='Voice that speaks the prompts.')
    gather_input = fields.Boolean(help='Ask the caller to press keys or speak to choose where the call goes.')
    gather_input_type = fields.Selection(string='Input Type',
        selection=[
            ('dtmf', 'DTMF'),
            ('speech', 'Speech'),
            ('dtmf speech', 'DTMF + speech'),
        ],
        required=True, default='dtmf',
        help='Whether the caller chooses by pressing keys, by speaking, or either.')
    gather_timeout = fields.Integer(string='Timeout', default=5,
        help='Seconds to wait for the caller to choose.')
    gather_hints = fields.Char('Hints', default='This is a phrase I expect to hear, department name or extension number',
        help='Words the caller is expected to say, to help speech recognition.')
    prompt_message = fields.Text('Prompt Message',
        default='Welcome to our company! Please enter the extension number of person '
                'you wish to dial or wait 5 seconds till I start connecting your call',
        help='Message played to the caller before the choice.')
    invalid_input_message = fields.Text(default='We received wrong input. Please try again!',
        help="Message played when the caller's choice is not recognised.")
    gather_digits = fields.Integer(required=True, default=1,
        help='How many keys the caller presses to make a choice.')
    ring_users = fields.Many2many('connect.user', help='Users rung when the caller makes no choice.')
    record_calls = fields.Boolean(help='Record calls that pass through this call flow.')
    asks_ai_consent = fields.Boolean(
        string='Asks to Agree to AI',
        help='The prompt says the caller will speak with an AI assistant, and choosing it means they agree. '
             'The wording and the time are kept with the call, and the AI notice is not said again.')
    voicemail_prompt = fields.Text(
        help='Message played before recording callflow voicemail. '
             'Callflow voicemail takes precedence over user voicemail inside '
             'callflows; direct user routing keeps user voicemail behavior.')
    voicemail_enabled = fields.Boolean(
        help='Enable callflow voicemail after no callflow action handles the '
             'caller. Requires a voicemail prompt.')

    def create_extension(self):
        self.ensure_one()
        return self.env[self._fields['exten'].comodel_name].create_extension(self, self._name)

    @api.model
    def _get_language_selection(self):
        return list(TTS_LANGUAGES)

    @api.private
    @api.model
    def gather_action(self, flow_id, request):
        callflow = self.browse(flow_id)
        choice = callflow.choices.filtered(
            lambda x: x.choice_digits == request.get('Digits') or
                (x.speech and request.get('SpeechResult') and x.speech in
                request.get('SpeechResult', '')))
        if not choice and callflow.asks_ai_consent and request.get('SpeechResult'):
            # Words that are no choice may be the caller's own phrase, which the assistant's check knows.
            choice = callflow.choices.filtered(lambda x: x.exten.model == 'mnx.agent')[:1]
            request = dict(request, SpokenPhrase=request['SpeechResult'])
        if not choice:
            logger.warning('No matching IVR choice in call flow %s (%s)', callflow.id, self._name)
            return callflow.render(request=request, params={'invalid_input': True})
        return choice[0].exten.render(request=request)

    def _get_gather_hints(self):
        self.ensure_one()
        hints = (self.gather_hints or '').strip()
        if hints and 'speech' in (self.gather_input_type or ''):
            return hints
        return None

    def get_prompt_message(self, response):
        debug(self, 'Playing prompt for call flow %s' % self.id)
        response.say(self.prompt_message, language=self.language, voice=self.voice)

    def get_gather_invalid_input_message(self, response):
        response.say(self.invalid_input_message, language=self.language, voice=self.voice)

    def get_voicemail_prompt_message(self, response):
        response.say(self.voicemail_prompt, language=self.language, voice=self.voice)

    def _has_voicemail_prompt(self):
        """Whether this callflow has something to play before the beep."""
        return bool(self.voicemail_prompt)

    def _on_voicemail(self, request):
        """Hook called as the caller is sent to this callflow's voicemail."""
