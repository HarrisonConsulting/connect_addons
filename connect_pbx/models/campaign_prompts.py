# -*- coding: utf-8 -*-
"""The recorded and spoken prompts of a campaign, and the disclosures a
contact hears before its message."""

import logging

from odoo import api, fields, models
from odoo.addons.connect.models.settings import debug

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
        """Synchronously render prompt/closing audios so the Twilio
        action webhook fetches a cached utterance URL instead of blocking
        on live synthesis. Failures are logged but not raised — the
        per-audio fallback in get_*_message still emits <Say>.
        """
        self.ensure_one()
        for audio_field in ('message_audio_id', 'closing_audio_id'):
            audio = self[audio_field]
            if not audio:
                continue
            try:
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
        try:
            self.message_audio_id.play_on(gather, record=self)
        except Exception as e:
            logger.error('Audio render failed for callout %s prompt: %s', self.id, e)

    def get_closing_message(self, response):
        """Play closing_audio_id before hangup. No-op when unset."""
        debug(self, 'Saying closing message for CallOut {}'.format(self.name))
        if not self.closing_audio_id:
            return
        try:
            self.closing_audio_id.play_on(response, record=self)
        except Exception as e:
            logger.error('Audio render failed for callout %s closing: %s', self.id, e)

    def _has_closing_prompt(self):
        return bool(self.closing_audio_id)

    def _twilio_preamble(self, response):
        # The AI disclosure is the first thing the callee hears, before any
        # recording notice or campaign message.
        self.env['connect.audio'].play_ai_disclosure(response, self._ai_company())
        # Uniform "recording for quality assurance" notice — the SAME
        # connect.audio the realtime voice-agent origination plays — emitted to
        # the callee before the campaign message/gather. Resolved via the
        # shared config param so the wording stays in one place. Defensive: a
        # render failure is logged and the campaign TwiML proceeds without it.
        notice_audio = self.env['connect.audio'].sudo().resolve_qa_recording_notice()
        if notice_audio:
            try:
                notice_audio.play_on(response)
            except Exception as e:
                logger.warning(
                    'QA recording notice render failed for callout %s '
                    '(campaign proceeds without it): %s', self.id, e)
        return response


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
