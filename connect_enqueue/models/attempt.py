# -*- coding: utf-8 -*-

import logging
from odoo import fields, models, api

logger = logging.getLogger(__name__)

# Map Twilio call status to attempt outcome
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
    _name = 'connect.queue.attempt'
    _description = 'Queue Agent Dial Attempt'
    _order = 'started_at desc'
    _rec_name = 'display_name'

    # Relationships
    # Field kept as `queue_entry_id` for ORM compat with downstream callers;
    # it now points to connect.task.
    queue_entry_id = fields.Many2one(
        'connect.task',
        string='Task',
        required=False,
        ondelete='cascade',
        index=True,
        help='Task this dial attempt belongs to.',
    )
    agent_id = fields.Many2one(
        'connect.user',
        string='Agent',
        required=True,
        index=True,
        help='Agent who was dialed in this attempt'
    )
    channel_id = fields.Many2one(
        'connect.channel',
        string='Channel',
        ondelete='set null',
        help='The Twilio channel/call leg for this attempt'
    )

    # Timing
    attempt_number = fields.Integer(
        'Attempt #',
        default=1,
        help='Which retry cycle this attempt belongs to'
    )
    started_at = fields.Datetime(
        'Started',
        default=fields.Datetime.now,
        required=True,
        index=True,
        help='When this dial attempt was initiated'
    )
    ended_at = fields.Datetime('Ended', help='When this dial attempt concluded')
    duration = fields.Integer(
        'Duration (s)',
        compute='_compute_duration',
        store=True
    )
    duration_human = fields.Char(
        'Duration',
        compute='_compute_duration',
        store=True
    )

    # Outcome
    outcome = fields.Selection([
        ('ringing', 'Ringing'),
        ('answered', 'Answered'),
        ('no_answer', 'No Answer'),
        ('busy', 'Busy'),
        ('failed', 'Failed'),
        ('canceled', 'Canceled'),
    ], default='ringing', required=True, index=True,
       help='Result of this dial attempt')

    # Error tracking
    error_code = fields.Char('Error Code', help='Twilio error code if the attempt failed')
    error_message = fields.Text('Error Message', help='Detailed error description if the attempt failed')

    # Channel type used (sip or client)
    channel_type = fields.Char('Channel Type', help='sip or client')

    # Computed fields
    display_name = fields.Char(compute='_compute_display_name', store=True)
    is_successful = fields.Boolean(
        'Successful',
        compute='_compute_is_successful',
        store=True
    )

    # Related fields for easy access (now relate through connect.task)
    queue_id = fields.Many2one(
        related='queue_entry_id.queue_id',
        store=True,
        string='Queue'
    )
    caller_number = fields.Char(
        related='queue_entry_id.caller_number',
        string='Caller'
    )

    @api.depends('started_at', 'ended_at')
    def _compute_duration(self):
        for attempt in self:
            if attempt.ended_at and attempt.started_at:
                delta = attempt.ended_at - attempt.started_at
                attempt.duration = int(delta.total_seconds())
                # Format as MM:SS or HH:MM:SS
                total_secs = attempt.duration
                if total_secs >= 3600:
                    hours = total_secs // 3600
                    mins = (total_secs % 3600) // 60
                    secs = total_secs % 60
                    attempt.duration_human = f'{hours}:{mins:02d}:{secs:02d}'
                else:
                    mins = total_secs // 60
                    secs = total_secs % 60
                    attempt.duration_human = f'{mins}:{secs:02d}'
            else:
                attempt.duration = 0
                attempt.duration_human = '0:00'

    @api.depends('agent_id', 'outcome', 'attempt_number')
    def _compute_display_name(self):
        for attempt in self:
            agent_name = attempt.agent_id.name if attempt.agent_id else 'Unknown'
            attempt.display_name = f'{agent_name} - {attempt.outcome} (#{attempt.attempt_number})'

    @api.depends('outcome')
    def _compute_is_successful(self):
        for attempt in self:
            attempt.is_successful = attempt.outcome == 'answered'

    def mark_outcome(self, outcome, error_code=None, error_message=None):
        """Update attempt with final outcome"""
        self.ensure_one()
        vals = {
            'outcome': outcome,
            'ended_at': fields.Datetime.now(),
        }
        if error_code:
            vals['error_code'] = error_code
        if error_message:
            vals['error_message'] = error_message
        self.write(vals)
        logger.info(f'Attempt {self.id} for agent {self.agent_id.name} marked as {outcome}')

    @api.model
    def update_from_twilio_status(self, channel, twilio_status, error_code=None, error_message=None):
        """
        Update attempt outcome based on Twilio call status.
        Called from channel.on_call_status webhook.
        """
        attempt = self.search([('channel_id', '=', channel.id)], limit=1)
        if not attempt:
            return False

        # Only update if not already finalized
        if attempt.outcome == 'ringing':
            outcome = TWILIO_STATUS_TO_OUTCOME.get(twilio_status, 'failed')
            attempt.mark_outcome(outcome, error_code, error_message)
            return True
        return False
