# -*- coding: utf-8 -*-
"""connect.channel.handler.voice — voice channel handler.

Wraps the voice dial / accept / close pipeline so the dispatcher router
can call `handler.offer(reservation)` uniformly. Every primitive
delegates DIRECTLY to the dispatcher's bridge / standard dial methods —
NEVER back through `_dial_agent_for_reservation`, which itself routes
through this handler and would recurse.

Supervisor primitives: the Twilio Conference Participant API logic is
invoked here via the audited supervisor.py controller dispatch. The
handler keeps the Twilio HTTP work in one place per channel.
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
        recursion for voice. Invoke the underlying dial primitive on the
        dispatcher directly instead:
          - bridge tasks  -> `_dial_agent_for_bridge`
          - non-bridge    -> `_dial_agent_standard`

        Wraps the dial call so a Twilio failure registers a
        ``channel_error`` health.event row, surfacing through the
        ``channel_error_rate`` invariant.
        """
        Disp = self.env['connect.dispatcher']
        try:
            if reservation.task_id.is_bridge:
                return Disp._dial_agent_for_bridge(reservation)
            return Disp._dial_agent_standard(reservation)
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
        """Voice accept fires from Twilio call-status webhook (channel.py
        on_call_status); the explicit accept here is rare but supported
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
    # handler owns the channel-specific Twilio call.
    # ------------------------------------------------------------------

    def _twilio_client(self):
        return self.env['connect.settings'].sudo().get_client()

    def _add_participant(self, task, supervisor, action):
        """Add the supervisor as a Twilio Conference Participant.

        Returns the participant's CallSid (audit binding). Raises on
        Twilio API errors so the caller can roll back the audit row.
        Mirrors the legacy implementation in supervisor.py — that file
        now delegates here through `handler.monitor/coach/barge`.
        """
        from urllib.parse import urljoin
        client = self._twilio_client()
        connect_user = supervisor.connect_user_id
        if not connect_user:
            raise UserError(_(
                'Supervisor agent has no connect.user; configure SIP / '
                'web phone first.'))
        if not task.conference_sid:
            raise UserError(_(
                'Task %(t)s has no active conference (state=%(s)s).',
                t=task.id, s=task.state))

        default_callerid = self.env['connect.twilio.outgoing_callerid'].sudo().search(
            [('is_default', '=', True)], limit=1)
        from_number = default_callerid.number or False
        if not from_number:
            raise UserError(_('No default outbound number configured.'))

        api_url = self.env['connect.settings'].sudo().get_param(
            'api_url') or ''
        status_url = urljoin(
            api_url, 'twilio/webhook/queue/supervisor_status')

        kwargs = dict(
            from_=from_number,
            to=(f'client:{connect_user.uri}'
                if connect_user.client_enabled
                else f'sip:{connect_user.uri}'),
            status_callback=status_url,
            status_callback_event=['completed'],
            status_callback_method='POST',
        )
        if action == 'monitor':
            beep = bool(getattr(
                task.queue_id, 'supervisor_monitor_beep', False))
            kwargs.update(muted=True, beep=beep)
        elif action == 'coach':
            agent_call_sid = self._resolve_agent_call_sid(task)
            if not agent_call_sid:
                raise UserError(_(
                    'No agent CallSid available for coaching.'))
            kwargs.update(
                coaching=True,
                call_sid_to_coach=agent_call_sid,
                muted=False, beep=False)
        elif action == 'barge':
            kwargs.update(muted=False, beep=True)
        else:
            raise UserError(_('Unknown action: %s') % action)

        participant = client.conferences(
            task.conference_sid).participants.create(**kwargs)
        return (getattr(participant, 'call_sid', None)
                or getattr(participant, 'sid', None))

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
        """Voice monitor = silent muted Twilio Conference participant."""
        sid = self._add_participant(task, supervisor, 'monitor')
        _logger.info(
            '[channel:voice] event=supervisor_join task_id=%s '
            'supervisor_id=%s mode=monitor sid=%s',
            task.id, supervisor.id if supervisor else None, sid)
        return sid

    def coach(self, task, supervisor):
        """Voice coach = whisper-only Twilio Conference participant."""
        sid = self._add_participant(task, supervisor, 'coach')
        _logger.info(
            '[channel:voice] event=supervisor_join task_id=%s '
            'supervisor_id=%s mode=coach sid=%s',
            task.id, supervisor.id if supervisor else None, sid)
        return sid

    def barge(self, task, supervisor):
        """Voice barge = full-3-way Twilio Conference participant."""
        sid = self._add_participant(task, supervisor, 'barge')
        _logger.info(
            '[channel:voice] event=supervisor_join task_id=%s '
            'supervisor_id=%s mode=barge sid=%s',
            task.id, supervisor.id if supervisor else None, sid)
        return sid
