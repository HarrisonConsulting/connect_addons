# -*- coding: utf-8 -*-
"""connect.conversation.session — Twilio Conversations session wrapper.

Lightweight task-scoped record that mirrors the Twilio Conversation's
identity and counts; surfaces in admin views for diagnostics. The
Conversation itself lives on Twilio's side; this model keeps a local
index so tests / health checks can spot orphans (a session whose task
is gone) and idle sessions (`session_idle_timeout` exceeded) without
hammering the Twilio API.

The ``_cron_close_idle_sessions`` reconciler closes chat/sms/email sessions
whose last_activity_at is older than the queue's ``session_idle_timeout``
(per-channel). Without this cron, non-voice reservations leak forever and
the per-(agent, channel) EXCLUDE blocks new offers to that agent until close.
"""

import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


# Per-channel default fallbacks when queue.session_idle_timeout JSON dict
# isn't populated. Voice ignores idle timeout (Twilio call-end events drive
# close); email defaults to 24h; chat 10m; sms 30m.
_DEFAULT_IDLE_TIMEOUTS = {
    'voice': 0,
    'chat': 600,
    'sms': 1800,
    'email': 86400,
}


def _resolve_idle_timeout(queue, channel):
    """Return the idle-timeout (seconds) for `channel` on `queue`.

    Reads the per-channel override from
    ``queue.session_idle_timeout_per_channel`` (JSON dict) when set;
    falls back to the legacy scalar ``queue.session_idle_timeout``;
    finally falls back to ``_DEFAULT_IDLE_TIMEOUTS[channel]``.
    """
    if not queue:
        return _DEFAULT_IDLE_TIMEOUTS.get(channel, 600)
    per_channel = getattr(queue, 'session_idle_timeout_per_channel', None)
    if isinstance(per_channel, dict) and channel in per_channel:
        try:
            v = int(per_channel[channel])
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass
    legacy = getattr(queue, 'session_idle_timeout', None)
    if legacy:
        return int(legacy)
    return _DEFAULT_IDLE_TIMEOUTS.get(channel, 600)


class ConnectConversationSession(models.Model):
    _name = 'connect.conversation.session'
    _description = 'Connect Conversation Session'
    _order = 'started_at desc, id desc'
    _rec_name = 'twilio_conversation_sid'

    task_id = fields.Many2one(
        'connect.task', required=True, ondelete='cascade', index=True,
        help='Task this conversation session belongs to.',
    )
    twilio_conversation_sid = fields.Char(
        required=True, index=True,
        help='Twilio Conversations SID. Authoritative on the Twilio side; '
             'this field is the local index.',
    )
    customer_identity = fields.Char(
        required=True,
        help='Customer participant identity — phone number for SMS, '
             'chat user identifier for web chat.',
    )
    state = fields.Selection(
        [('open', 'Open'),
         ('closed', 'Closed')],
        default='open', required=True, index=True,
    )
    started_at = fields.Datetime(
        default=fields.Datetime.now, required=True, index=True)
    ended_at = fields.Datetime(index=True)
    last_activity_at = fields.Datetime(
        index=True,
        help='Updated by the message_added webhook; the idle reconciler '
             'closes sessions older than queue.session_idle_timeout.',
    )
    message_count = fields.Integer(
        default=0,
        help='Total messages observed on this session (reporting).',
    )

    _sid_uniq = models.Constraint(
        'UNIQUE(twilio_conversation_sid)',
        'A Twilio Conversation SID has at most one session row.',
    )

    # ------------------------------------------------------------------
    # Idle-session reconciler cron
    # ------------------------------------------------------------------

    @api.model
    def _cron_close_idle_sessions(self):
        """Close conversation sessions inactive past the channel timeout.

        For each open session, compares ``now - last_activity_at`` to
        the per-channel ``session_idle_timeout``. When exceeded,
        dispatches the per-channel handler's ``close`` on the task's
        current reservation (if any) AND marks the session closed.
        """
        Disp = self.env['connect.dispatcher']
        now = fields.Datetime.now()
        sessions = self.search([
            ('state', '=', 'open'),
            ('last_activity_at', '!=', False),
        ])
        closed = 0
        skipped = 0
        for s in sessions:
            channel = s.task_id.task_channel if s.task_id else None
            timeout = _resolve_idle_timeout(
                s.task_id.queue_id if s.task_id else None, channel or 'chat')
            if timeout <= 0:
                # Channel ignores idle timeout (voice).
                continue
            elapsed = (now - s.last_activity_at).total_seconds()
            if elapsed <= timeout:
                skipped += 1
                continue
            # Close via channel handler (chat/sms/email semantics).
            try:
                handler = Disp._get_handler(channel) if channel else False
                if (handler is not False and s.task_id
                        and s.task_id.current_reservation_id):
                    handler.close(
                        s.task_id.current_reservation_id, 'timed_out')
            except Exception:
                _logger.exception(
                    '[reconciler] event=idle_close_failed session_id=%s '
                    'task_id=%s channel=%s',
                    s.id, s.task_id.id if s.task_id else None, channel)
            try:
                s.write({'state': 'closed', 'ended_at': now})
                closed += 1
            except Exception:
                _logger.exception(
                    '[reconciler] event=idle_close_write_failed '
                    'session_id=%s', s.id)
        # Heartbeat for the health check.
        try:
            self.env['ir.config_parameter'].sudo().set_param(
                'connect_enqueue.idle_session_reconciler_last_run',
                now.isoformat())
        except Exception:
            _logger.exception(
                '[reconciler] event=heartbeat_write_failed')
        _logger.info(
            '[reconciler][phase5] event=idle_close_tick '
            'evaluated=%s closed=%s skipped=%s',
            len(sessions), closed, skipped)
        return closed
