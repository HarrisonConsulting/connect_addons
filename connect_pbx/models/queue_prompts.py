# -*- coding: utf-8 -*-
"""The recorded and spoken prompts of a queue: one audio field per prompt,
each falling back to the prompt seeded under this module."""

import logging

from odoo import fields, models

from odoo.addons.connect.tools import carrier as neutral
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

from .audio_referrer_mixin import SELECTABLE_AUDIO_STATES, URL_PLAYABLE_AUDIO_SOURCES

_logger = logging.getLogger(__name__)


class _ProgramVerbs:
    """What connect.audio.play_on plays, collected as program verbs."""

    def __init__(self):
        self.verbs = []

    def play(self, url):
        self.verbs.append(neutral.Play(url))

    def say(self, text, voice=None):
        self.verbs.append(neutral.Say(text, voice=voice))

# The queue prompt kinds a recording can replace: (queue field, seed).
PROMPT_AUDIO = {
    'greeting': ('greeting_audio_id', 'audio_queue_greeting'),
    'position': ('position_audio_id', 'audio_queue_position'),
    'please_hold': (None, 'audio_sys_please_hold'),
}


class ConnectQueue(models.Model):
    _inherit = 'connect.queue'

    wait_music_audio_id = fields.Many2one(
        'connect.audio',
        string='Wait Music',
        ondelete='set null',
        domain=[
            ('state', 'in', SELECTABLE_AUDIO_STATES),
            ('source', 'in', URL_PLAYABLE_AUDIO_SOURCES),
        ],
        help='Audio asset looped while the caller waits. Leave empty for '
             'the Default Hold Music URL setting, or the carrier\'s own hold '
             'music when that is empty too (silence where the carrier has none).',
    )

    overflow_audio_id = fields.Many2one(
        'connect.audio',
        string='Overflow Message',
        ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Audio played to the caller when max wait time is exceeded.')

    # Caller-facing audio prompts (sourced via connect.audio for tokenized rendering)
    welcome_back_audio_id = fields.Many2one(
        'connect.audio', string='Welcome-Back Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played when a returning callback caller is bridged back to the queue.')

    pin_invalid_audio_id = fields.Many2one(
        'connect.audio', string='PIN Invalid Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played when an entered PIN does not match any callback request.')

    pin_expired_audio_id = fields.Many2one(
        'connect.audio', string='PIN Expired Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played when an entered PIN matches but is past its TTL.')

    rejoin_offer_audio_id = fields.Many2one(
        'connect.audio', string='Rejoin Offer Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played after invalid/expired PIN to offer rejoining the main queue.')

    bridge_hold_audio_id = fields.Many2one(
        'connect.audio', string='Bridge Hold Music', ondelete='set null',
        domain=[
            ('state', 'in', SELECTABLE_AUDIO_STATES),
            ('source', 'in', URL_PLAYABLE_AUDIO_SOURCES),
        ],
        help='Audio looped while the returning caller waits in the bridge conference.')

    pin_delivery_voice_audio_id = fields.Many2one(
        'connect.audio', string='PIN Delivery (voice)', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Spoken to the caller when delivering a PIN via voice. '
             'Tokens: {pin_spoken}, {callback_pin_ttl_minutes}.')

    pin_delivery_sms_audio_id = fields.Many2one(
        'connect.audio', string='PIN Delivery (SMS)', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Body sent to the caller as SMS when delivering a PIN. '
             'Tokens: {callback_pin}, {callback_pin_ttl_minutes}.')

    # ------------------------------------------------------------------
    # Caller prompts (operator-managed connect.audio). Each field is NULL by
    # default; the code falls back to the seeded global record (env.ref) when
    # NULL and to a hard-coded literal say when even that fails — so a missing
    # or mis-rendered audio NEVER drops the prompt. See data/audio_phase6.xml.
    # ------------------------------------------------------------------
    greeting_audio_id = fields.Many2one(
        'connect.audio', string='Entry Greeting', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='One-time greeting played to the caller on entry, BEFORE they '
             'join the hold conference. NULL falls back to the seeded '
             'connect_pbx.audio_queue_greeting, then to a literal.')

    position_audio_id = fields.Many2one(
        'connect.audio', string='Position Announcement', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Repeating "You are number N in the queue." line played in the '
             'hold loop for position > 1. The synthetic {position} token is '
             'substituted in code (str.format), so this audio is NOT '
             'is_dynamic. Position 1 ("You are next in line.") stays a code '
             'literal. NULL falls back to the seeded '
             'connect_pbx.audio_queue_position, then to a literal.')

    overflow_callback_audio_id = fields.Many2one(
        'connect.audio', string='Overflow Callback Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played on the callback overflow action, after overflow_audio_id, '
             'just before hangup ("You will receive a callback ... Goodbye."). '
             'NULL falls back to seeded connect_pbx.audio_overflow_callback.')

    callback_pin_saved_audio_id = fields.Many2one(
        'connect.audio', string='Callback Saved (PIN rejoin)',
        ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Confirmation played when a PIN-rejoin callback is saved. NULL '
             'falls back to seeded connect_pbx.audio_callback_pin_saved.')

    callback_saved_audio_id = fields.Many2one(
        'connect.audio', string='Callback Saved (direct connect)',
        ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Confirmation played when a direct-connect callback is saved. '
             'NULL falls back to seeded connect_pbx.audio_callback_saved.')

    pin_entry_prompt_audio_id = fields.Many2one(
        'connect.audio', string='PIN Entry Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played in the PIN-gather prompt ("Please enter your six digit '
             'P. I. N."). NULL falls back to seeded '
             'connect_pbx.audio_pin_entry_prompt.')

    callback_offer_audio_id = fields.Many2one(
        'connect.audio', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='IVR audio prompt offering the callback option.')

    whisper_audio_id = fields.Many2one(
        'connect.audio', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Audio played to the agent BEFORE the caller is connected. '
             'Tokens: {queue_name}, {caller_name}, {caller_number_spoken}, '
             '{priority}.')

    def _prompt_audio(self, field_name, seed=None):
        """The queue's own audio for `field_name`, else the prompt seeded as `seed`."""
        audio = self[field_name] if field_name and self else self.env['connect.audio']
        if not audio and seed:
            audio = self.env.ref(f'connect_pbx.{seed}', raise_if_not_found=False)
        return audio or None

    def _queue_prompt(self, kind, ctx=None):
        """Prompt `kind` from the queue's audio, else its seed, else spoken.

        A file or URL recording plays; a text-to-speech recording is spoken
        from its text, with the context's values (such as {position})
        substituted, or its template resolved against the task.
        """
        verb = super()._queue_prompt(kind, ctx)
        field_name, seed = PROMPT_AUDIO.get(kind, (None, None))
        if verb is None or not (field_name or seed):
            return verb
        audio = self._prompt_audio(field_name, seed)
        if not audio:
            return verb
        ctx = ctx or {}
        task = ctx.get('task')
        values = {key: value for key, value in ctx.items() if key != 'task'}
        try:
            url = (audio.get_play_url(record=task)
                   if audio.source != 'twilio_tts' else None)
            if url:
                return neutral.Play(url)
            if values:
                text = (audio.static_text or '').format(**values)
            elif audio.is_dynamic:
                text = audio._resolve_template(task)
            else:
                text = audio.static_text or ''
            if text:
                return neutral.Say(text)
        except Exception:
            _logger.exception(
                '[queue] event=caller_prompt_render_failed queue_id=%s '
                'audio_id=%s', self.id, audio.id)
        return verb

    def _prompt_verb(self, field_name, literal, seed, task):
        """The queue's `field_name` audio, else the prompt seeded as `seed`,
        played or spoken for `task`; `literal` spoken in the system voice
        when there is neither or it cannot be rendered."""
        audio = self._prompt_audio(field_name, seed)
        if audio:
            try:
                played = _ProgramVerbs()
                audio.sudo().play_on(played, record=task)
                if played.verbs:
                    return played.verbs[0]
            except Exception as exc:
                reraise_if_concurrency_retry(exc)
                _logger.exception(
                    '[queue] event=caller_prompt_failed queue_id=%s '
                    'audio_id=%s', self.id, audio.id)
        return neutral.Say(
            literal, voice=self.env['connect.settings'].get_system_voice())
