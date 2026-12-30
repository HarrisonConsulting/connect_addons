# -*- coding: utf-8 -*-
"""The disclosures a contact hears before a Twilio campaign message."""

import logging

from odoo import models

from odoo.addons.connect.models.callout.callout import PromptMissing
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

logger = logging.getLogger(__name__)


class CallOut(models.Model):
    _inherit = 'connect.callout'

    def _twilio_preamble(self, response):
        # The AI disclosure is the first thing the callee hears, before any
        # recording notice or campaign message. The recording notice is the
        # same audio the realtime voice-agent origination plays.
        Audio = self.env['connect.audio'].sudo()
        try:
            Audio.play_ai_disclosure(response, self._ai_company(), speak=False)
        except Exception as error:
            reraise_if_concurrency_retry(error)
            logger.error('Callout %s: the AI disclosure cannot be played (%s)', self.id, type(error).__name__)
            raise PromptMissing('The AI disclosure cannot be played.') from error
        self._play_owed(Audio.resolve_qa_recording_notice(), response, 'recording notice')
        return response
