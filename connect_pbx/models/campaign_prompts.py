# -*- coding: utf-8 -*-
"""The recorded and spoken prompts of a campaign, and the disclosures a
contact hears before its message."""

import logging

from odoo import api, fields, models
from odoo.addons.connect.models.callout.callout import PromptMissing
from odoo.addons.connect.models.settings import debug
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

from .audio_referrer_mixin import SELECTABLE_AUDIO_STATES

logger = logging.getLogger(__name__)


class CallOut(models.Model):
    _name = 'connect.callout'
    _inherit = ['connect.callout', 'connect.tts.mixin', 'connect.audio.referrer.mixin']

    _audio_reference_fields = (
        'message_audio_id', 'closing_audio_id',
    )

    _audio_reference_trigger_fields = ('status',)

    # Running campaigns are reachability entry points. Status flips and
    # audio-field changes both shift the graph.
    _audio_reachability_fields = (
        'status',
        'message_audio_id', 'closing_audio_id',
    )

    message_audio_id = fields.Many2one('connect.audio', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        string='Message Audio',
        help="The primary audio prompt or announcement played upon connect. Supports dynamic placeholders (e.g., {name}) for personalized TTS.")

    message_preview = fields.Html(
        related='message_audio_id.latest_utterance_id.preview_audio',
        string='Message Preview', sanitize=False)

    closing_audio_id = fields.Many2one('connect.audio', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        string='Closing Audio',
        help="The final audio recording played immediately before hanging up the call on exit paths.")

    closing_preview = fields.Html(
        related='closing_audio_id.latest_utterance_id.preview_audio',
        string='Closing Preview', sanitize=False)

    def _ensure_prompts_cached(self):
        """Synchronously render prompt/closing audios so the carrier's
        action webhook fetches a cached utterance URL instead of blocking
        on live synthesis. Failures are logged but not raised — the
        per-audio fallback in get_*_message still emits <Say>.
        """
        self.ensure_one()
        for audio_field in ('message_audio_id', 'closing_audio_id'):
            audio = self[audio_field]
            if not audio:
                continue
            self.env.flush_all()
            try:
                with self.env.cr.savepoint():
                    audio.render(record=self)
            except Exception as e:
                logger.warning(
                    'Pre-cache failed for callout %s %s: %s — fallback to <Say>.',
                    self.id, audio_field, e)

    def get_prompt_message(self, gather):
        """Play message_audio_id into the gather. Silent no-op when unset —
        upstream render() always invokes this under gather_input so a
        campaign without a prompt audio lands in a silent Gather by design.
        """
        debug(self, 'Saying prompt message for CallOut {}'.format(self.name))
        if not self.message_audio_id:
            return
        self._play_owed(self.message_audio_id, gather, 'campaign message')

    def _play_owed(self, audio, response, what):
        """Play AUDIO, which the contact must hear, or raise PromptMissing naming WHAT."""
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                played = audio.play_on(response, record=self)
                if not (played.file or played.filename or (played.rendered_text or '').strip()):
                    raise ValueError('nothing to play')
        except Exception as error:
            reraise_if_concurrency_retry(error)
            logger.error('Callout %s: the %s cannot be played (%s)', self.id, what, type(error).__name__)
            raise PromptMissing('The %s cannot be played.' % what) from error

    def get_closing_message(self, response):
        """Play closing_audio_id before hangup, or say its text. No-op when unset.

        Without a prompt or a keypress to wait for, it is all the contact hears.
        """
        debug(self, 'Saying closing message for CallOut {}'.format(self.name))
        if not self.closing_audio_id:
            return
        if not (self.message_audio_id or self.gather_input):
            self._play_owed(self.closing_audio_id, response, 'campaign message')
            return
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                self.closing_audio_id.play_on(response, record=self)
        except Exception as e:
            logger.error('Audio render failed for callout %s closing: %s', self.id, e)
            self.closing_audio_id.say_on(response, record=self)

    def _has_closing_prompt(self):
        return bool(self.closing_audio_id)


class AudioReferrersRegistration(models.Model):
    _inherit = 'connect.audio'

    def _audio_referrers(self):
        refs = super()._audio_referrers()
        # Running/paused campaigns actively dial contacts through these
        # prompts. Draft/cancelled/done campaigns don't route live calls —
        # the audio exists on the record but isn't reached.
        def _active(rec):
            if rec.status == 'running':
                return True
            return f'callout {rec.status}'
        refs.extend([
            ('connect.callout', 'message_audio_id', _active),
            ('connect.callout', 'closing_audio_id', _active),
        ])
        return refs

    @api.model
    def _reachability_entry_points(self):
        """Running callout campaigns are outbound entry points — same role
        as inbound DIDs for the may-reach BFS."""
        entries = list(super()._reachability_entry_points())
        entries.append(('connect.callout', [('status', '=', 'running')]))
        return entries

    @api.model
    def _reachability_successors(self, record):
        succ = list(super()._reachability_successors(record))
        if record._name == 'connect.callout':
            if record.message_audio_id:
                succ.append(('connect.audio', record.message_audio_id.id))
            if record.closing_audio_id:
                succ.append(('connect.audio', record.closing_audio_id.id))
        return succ
