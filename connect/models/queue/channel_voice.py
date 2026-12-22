# -*- coding: utf-8 -*-
"""connect.channel.handler.voice — voice channel handler.

Wraps the voice dial / accept / close pipeline so the dispatcher router
can call `handler.offer(reservation)` uniformly. Every primitive
delegates DIRECTLY to the dispatcher's bridge / standard dial methods —
NEVER back through `_dial_agent_for_reservation`, which itself routes
through this handler and would recurse.

Supervisor primitives reach the task's carrier through the carrier seam;
the audited supervisor controller dispatches to them.
"""

import logging

from odoo import _, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class ConnectChannelHandlerVoice(models.AbstractModel):
    _name = 'connect.channel.handler.voice'
    _inherit = 'connect.channel.handler'
    _description = 'Voice Channel Handler'

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def offer(self, reservation):
        """Voice offer — delegate DIRECTLY to bridge/standard dial.

        Calling `_dial_agent_for_reservation` here would resolve the
        channel handler and call `handler.offer()` again — infinite
        recursion for voice. Ask the task's carrier to offer the agent a
        leg instead.

        Wraps the dial call so a carrier failure registers a
        ``channel_error`` health.event row, surfacing through the
        ``channel_error_rate`` invariant.
        """
        try:
            return self.env['connect.carrier']._carrier_call(
                'offer_leg', reservation.task_id._carrier_provider(),
                reservation)
        except Exception as exc:
            _logger.exception(
                '[channel:voice] event=channel_error task_id=%s '
                'reservation_id=%s reason=dial_failed',
                reservation.task_id.id, reservation.id)
            self._record_channel_error(
                reservation.task_id, reservation,
                f'voice dial failed: {exc!s}')
            return False

    def accept(self, reservation):
        """Voice accept fires from the carrier's call-status webhook; the
        explicit accept here is rare but supported
        for parity with chat/sms/email.
        """
        return reservation._accept()

    def close(self, reservation, outcome):
        """Close is identical across channels — delegate to the reservation."""
        return reservation._close(outcome)

    def get_supported_actions(self, task, reservation=None):
        return []

    # ------------------------------------------------------------------
    # Supervisor primitives
    # ------------------------------------------------------------------
    # The controller owns authorization + audit-row bookkeeping; the
    # carrier owns the call it places.
    # ------------------------------------------------------------------

    SUPERVISE_CAPABILITY = {
        'monitor': 'supervise_listen',
        'coach': 'supervise_whisper',
        'barge': 'supervise_barge',
    }

    def _add_participant(self, task, supervisor, action):
        """Bring the supervisor into the task's room in `action` mode.

        Returns the supervisor leg's reference (the audit binding). Raises on
        carrier errors so the caller can roll back the audit row.
        """
        if action not in self.SUPERVISE_CAPABILITY:
            raise UserError(_('Unknown action: %s') % action)
        return self.env['connect.carrier']._carrier_call(
            self.SUPERVISE_CAPABILITY[action], task._carrier_provider(),
            task, supervisor)

    def _resolve_agent_call_sid(self, task):
        """Walk reservations for a usable agent CallSid (coach target)."""
        res = task.current_reservation_id
        if res and res.agent_call_sid:
            return res.agent_call_sid
        accepted = task.reservation_ids.filtered(
            lambda r: r.accepted_at and r.agent_call_sid).sorted(
                'accepted_at', reverse=True)
        return accepted[0].agent_call_sid if accepted else False

    def monitor(self, task, supervisor):
        """Voice monitor = a muted supervisor leg in the task's room."""
        sid = self._add_participant(task, supervisor, 'monitor')
        _logger.info(
            '[channel:voice] event=supervisor_join task_id=%s '
            'supervisor_id=%s mode=monitor sid=%s',
            task.id, supervisor.id if supervisor else None, sid)
        return sid

    def coach(self, task, supervisor):
        """Voice coach = a supervisor leg only the agent hears."""
        sid = self._add_participant(task, supervisor, 'coach')
        _logger.info(
            '[channel:voice] event=supervisor_join task_id=%s '
            'supervisor_id=%s mode=coach sid=%s',
            task.id, supervisor.id if supervisor else None, sid)
        return sid

    def barge(self, task, supervisor):
        """Voice barge = a supervisor leg everyone hears."""
        sid = self._add_participant(task, supervisor, 'barge')
        _logger.info(
            '[channel:voice] event=supervisor_join task_id=%s '
            'supervisor_id=%s mode=barge sid=%s',
            task.id, supervisor.id if supervisor else None, sid)
        return sid
