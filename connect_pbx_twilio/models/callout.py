# -*- coding: utf-8 -*-
"""The disclosures a contact hears before a Twilio campaign message."""

import logging

from odoo import models

logger = logging.getLogger(__name__)


class CallOut(models.Model):
    _inherit = 'connect.callout'

    def _twilio_preamble(self, response):
        # The AI disclosure is the first thing the callee hears, before any
        # recording notice or campaign message.
        self.env['connect.audio'].play_ai_disclosure(response, self._ai_company())
        # The recording notice is the same audio the realtime voice-agent
        # origination plays. A render failure is logged and the campaign
        # proceeds without it.
        notice_audio = self.env['connect.audio'].sudo().resolve_qa_recording_notice()
        if notice_audio:
            try:
                notice_audio.play_or_say(response)
            except Exception as e:
                logger.warning(
                    'QA recording notice render failed for callout %s '
                    '(campaign proceeds without it): %s', self.id, e)
        return response
