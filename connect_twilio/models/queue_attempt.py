# -*- coding: utf-8 -*-

from odoo import api, models

# Twilio call status to attempt outcome.
TWILIO_STATUS_TO_OUTCOME = {
    'queued': 'ringing',
    'ringing': 'ringing',
    'in-progress': 'answered',
    'completed': 'answered',
    'busy': 'busy',
    'no-answer': 'no_answer',
    'failed': 'failed',
    'canceled': 'canceled',
}


class QueueAttempt(models.Model):
    _inherit = 'connect.queue.attempt'

    @api.model
    def update_from_twilio_status(self, channel, twilio_status, error_code=None, error_message=None):
        """Finalize the attempt on `channel` from a Twilio call status."""
        return self.update_from_outcome(
            channel, TWILIO_STATUS_TO_OUTCOME.get(twilio_status, 'failed'),
            error_code, error_message)
