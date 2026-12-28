# -*- coding: utf-8 -*-
"""A VoiceTel call-status callback drives the queue's agent and caller legs."""

import logging

from odoo import api, models

from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

from ..tools import canonical_call_sid
from .carrier import voicetel_status

_logger = logging.getLogger(__name__)

TERMINAL = ('completed', 'busy', 'failed', 'no-answer', 'canceled')


class Channel(models.Model):
    _inherit = 'connect.channel'

    @api.model
    @api.private
    def on_voicetel_call_status(self, params):
        status = voicetel_status(params.get('CallStatus'))
        if status != params.get('CallStatus'):
            params = dict(params, CallStatus=status)
        channel = super().on_voicetel_call_status(params)
        if channel and status in TERMINAL:
            self.sudo()._voicetel_queue_leg_ended(
                canonical_call_sid(params.get('CallSid')), status)
        return channel

    def _voicetel_queue_leg_ended(self, sid, status):
        """Close what a queue leg's end closes.

        An agent leg ending closes its reservation; when it was the
        connected agent, the room is ended too, so the caller is not left
        alone in it. Any other leg is a caller's: the task it holds or is
        connected on ends, and so does the agent's leg connected to it.
        """
        channel = self.search([('sid', '=', sid)], limit=1) if sid else self
        if channel and channel.is_queue_agent_dial:
            res = channel.reservation_id
            connected = bool(res and res.state == 'accepted'
                             and res.agent_call_sid == sid)
            self._close_reservation_for_agent_leg(channel, status)
            if connected and channel.queue_entry_id:
                self.env['connect.carrier']._voicetel_end_room(
                    channel.queue_entry_id)
            return
        try:
            self._close_reservation_for_caller_leg(sid)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[reservation] event=voicetel_caller_close_failed sid=%s', sid)
        if sid:
            self.env['connect.carrier']._voicetel_end_agent_legs(self.search([
                ('is_queue_agent_dial', '=', True),
                ('queue_entry_id.caller_sid', '=', sid),
                ('reservation_id.outcome', '=', 'completed'),
                ('status', 'not in', TERMINAL),
            ]))
