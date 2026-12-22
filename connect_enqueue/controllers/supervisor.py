# -*- coding: utf-8 -*-
"""Supervisor runtime controller — monitor / coach / barge.

Three jsonrpc routes (auth='user'):
    /connect_enqueue/supervisor/monitor — silent listen (muted, beep=False)
    /connect_enqueue/supervisor/coach   — whisper to agent only (coaching=True)
    /connect_enqueue/supervisor/barge   — full 3-way participant

Authorization: caller MUST be in ``connect_enqueue.group_connect_supervisor``;
otherwise routes return ``{success: False, error: 'unauthorized'}``.

Each call:
  1. Resolve task + supervisor agent.
  2. Authorize (group + agent registration).
  3. Open ``connect.supervisor.audit`` row (started_at = now).
  4. Twilio Conference Participant API: add supervisor to
     ``task.conference_sid`` with the appropriate flags.
  5. Transition supervisor's activity to monitoring/coaching/barged.
  6. Emit structured INFO log (sanitized payload).

Failures: audit row is preserved (started_at set, ended_at NULL); the
health check surfaces stale audit rows so a supervisor leg that never
hung up is visible.
"""

import logging

from odoo import _, fields, http
from odoo.exceptions import UserError, ValidationError
from odoo.http import request

from odoo.addons.connect_enqueue.models.log_utils import sanitize_payload

_logger = logging.getLogger(__name__)

_INTERNAL_ERROR = (
    'An internal error occurred. Please try again or contact support.')


_ACTION_TO_ACTIVITY_REF = {
    'monitor': 'connect_enqueue.activity_monitoring',
    'coach':   'connect_enqueue.activity_coaching',
    'barge':   'connect_enqueue.activity_barged',
}


class ConnectSupervisorController(http.Controller):

    # ------------------------------------------------------------------
    # Authorization helpers
    # ------------------------------------------------------------------

    def _resolve_supervisor_agent(self):
        """Return the connect.agent for the current user, or empty."""
        return request.env['connect.agent'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1)

    def _authorize_supervisor(self):
        """Check membership in the supervisor group; raise on failure."""
        group = request.env.ref(
            'connect_enqueue.group_connect_supervisor',
            raise_if_not_found=False)
        # Odoo 19: res.users.groups_id was renamed to group_ids; implied
        # membership flows through `all_group_ids`. Use the latter so a
        # supervisor that inherits the privilege via implied_ids is still
        # authorized. Precedent:
        #   /mnt/odoo/19.0/odoo/odoo/addons/base/models/res_users.py:257
        if not group or group.id not in request.env.user.all_group_ids.ids:
            raise UserError(_(
                'Supervisor permission required for this action.'))

    # ------------------------------------------------------------------
    # Twilio integration
    # ------------------------------------------------------------------

    def _twilio_client(self):
        return request.env['connect.settings'].sudo().get_client()

    def _resolve_agent_call_sid(self, task):
        """Walk reservations to find a usable agent CallSid for coach.

        Prefers ``current_reservation_id`` (live offer/accept) but falls
        back to the most-recently-accepted closed reservation when the
        current one is gone. Returns False when none has a CallSid.
        """
        res = task.current_reservation_id
        if res and res.agent_call_sid:
            return res.agent_call_sid
        # Most-recent accepted reservation (any outcome).
        accepted = task.reservation_ids.filtered(
            lambda r: r.accepted_at and r.agent_call_sid).sorted(
                'accepted_at', reverse=True)
        return accepted[0].agent_call_sid if accepted else False

    def _add_participant(self, task, supervisor, action):
        """Add the supervisor as a Conference Participant.

        Returns the participant's CallSid (for audit + close-on-hangup
        correlation). Raises on Twilio API errors so the caller can
        roll back the audit row.

        B5: passes ``status_callback`` so the supervisor leg fires the
        ``/twilio/webhook/queue/supervisor_status`` route on hangup; the
        webhook closes the open audit row. Without this, audit rows
        accumulate ``ended_at=NULL`` and the 4-hour health check fires
        WARNING on every legitimate session.

        S8: monitor `beep` is now configurable per-queue
        (``connect.queue.supervisor_monitor_beep``); jurisdictions that
        require an audible signal of a third-party listener can opt in.
        """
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

        # From: queue default number; To: supervisor's softphone URI.
        default_callerid = request.env['connect.twilio.outgoing_callerid'].sudo().search(
            [('is_default', '=', True)], limit=1)
        from_number = default_callerid.number or False
        if not from_number:
            raise UserError(_(
                'No default outbound number configured.'))

        # Supervisor-leg statusCallback URL.
        from urllib.parse import urljoin
        api_url = request.env['connect.settings'].sudo().get_param(
            'api_url') or ''
        status_url = urljoin(
            api_url, 'twilio/webhook/queue/supervisor_status')

        kwargs = dict(
            from_=from_number,
            to=f'client:{connect_user.uri}'
            if connect_user.client_enabled
            else f'sip:{connect_user.uri}',
            status_callback=status_url,
            status_callback_event=['completed'],
            status_callback_method='POST',
        )
        if action == 'monitor':
            # Silent listen: muted; beep is jurisdictionally configurable.
            beep = bool(getattr(
                task.queue_id, 'supervisor_monitor_beep', False))
            kwargs.update(muted=True, beep=beep)
        elif action == 'coach':
            # Walk reservations when current_reservation_id is closed.
            agent_call_sid = self._resolve_agent_call_sid(task)
            if not agent_call_sid:
                raise UserError(_(
                    'No agent CallSid available for coaching.'))
            kwargs.update(
                coaching=True,
                call_sid_to_coach=agent_call_sid,
                muted=False, beep=False)
        elif action == 'barge':
            # Full participant — beep alerts both legs.
            kwargs.update(muted=False, beep=True)
        else:
            raise ValidationError(_('Unknown action: %s') % action)

        participant = client.conferences(
            task.conference_sid).participants.create(**kwargs)
        return getattr(participant, 'call_sid', None) or getattr(
            participant, 'sid', None)

    def _rollback_participant(self, task, supervisor_call_sid):
        """S5 — best-effort: drop the supervisor leg from the conference.

        Used when the activity transition fails after participant create
        succeeded. Leaving the supervisor on the call without DB tracking
        violates I12 (no silent supervisor presence).
        """
        if not supervisor_call_sid or not task.conference_sid:
            return
        try:
            client = self._twilio_client()
            client.conferences(task.conference_sid).participants(
                supervisor_call_sid).delete()
        except Exception:
            _logger.warning(
                '[supervisor] event=rollback_participant_failed '
                'task_id=%s supervisor_call_sid=%s',
                task.id, supervisor_call_sid)

    # ------------------------------------------------------------------
    # Common dispatch
    # ------------------------------------------------------------------

    def _do_supervisor_action(self, task_id, action):
        """Shared body for monitor / coach / barge.

        Dispatch the channel-specific work through the per-channel handler
        so chat/sms/email tasks (which have no ``conference_sid``) route via
        ``handler.monitor / coach / barge`` instead of unconditionally calling
        the Twilio Conference API. Voice still ends up in the same Twilio
        Conference Participant create; the handler now owns that surface.

        Returns ``{success: bool, audit_id, error?}``. All caller-payload
        logs are routed through ``sanitize_payload``.
        """
        try:
            self._authorize_supervisor()
        except (UserError, ValidationError) as e:
            return {'success': False, 'error': str(e)}

        supervisor = self._resolve_supervisor_agent()
        if not supervisor:
            return {'success': False,
                    'error': _('No supervisor agent registered for user.')}

        task = request.env['connect.task'].sudo().browse(int(task_id))
        if not task.exists():
            return {'success': False, 'error': _('Unknown task.')}
        if task.state not in ('offered', 'assigned'):
            return {'success': False,
                    'error': _('Task not in an active call state.')}

        agent = task.assigned_agent_id or (
            task.current_reservation_id.agent_id
            if task.current_reservation_id else
            request.env['connect.agent'])
        if not agent:
            return {'success': False,
                    'error': _('Task has no assigned agent.')}
        if agent.id == supervisor.id:
            return {'success': False,
                    'error': _('Cannot supervise your own call.')}

        # Resolve the per-channel handler. No handler -> reject the
        # action with a clean error rather than crash on a missing
        # conference_sid.
        channel = task.task_channel or 'voice'
        handler = request.env['connect.dispatcher']._get_handler(channel)
        if handler is False:
            return {'success': False,
                    'error': _('No handler for channel %s.') % channel}
        method = getattr(handler, action, None)
        if method is None:
            return {'success': False,
                    'error': _('Action %(a)s not supported on %(c)s.',
                               a=action, c=channel)}

        # Emit structured INFO log; sanitize any payload bearing
        # caller-identifying data.
        _logger.info(
            '[supervisor] event=supervisor_action action=%s '
            'channel=%s supervisor_id=%s agent_id=%s task_id=%s payload=%s',
            action, channel, supervisor.id, agent.id, task.id,
            sanitize_payload({'task_id': task.id, 'action': action}))

        # Open the audit row BEFORE the channel call so any failure to
        # reach the channel runtime is still recorded (I12 — no silent
        # supervisor).
        Audit = request.env['connect.supervisor.audit'].sudo()
        audit = Audit.create({
            'supervisor_id': supervisor.id,
            'agent_id': agent.id,
            'task_id': task.id,
            'action': action,
        })

        # Channel-handler primitive. Voice returns a Twilio CallSid;
        # chat/sms return True (Conversations participant SID is opaque
        # to audit binding); email returns True (no SID at all).
        try:
            result = method(task, supervisor)
        except (UserError, ValidationError) as e:
            audit.write({'ended_at': audit.started_at,
                         'notes': f'channel_error: {e}'})
            return {'success': False, 'error': str(e)}
        except Exception:
            _logger.exception(
                '[supervisor] event=supervisor_channel_failed '
                'audit_id=%s action=%s task_id=%s channel=%s',
                audit.id, action, task.id, channel)
            audit.write({'ended_at': audit.started_at,
                         'notes': 'channel_error'})
            return {'success': False, 'error': _INTERNAL_ERROR}

        if not result:
            # Handler explicitly refused (e.g. email coach is N/A). Close
            # the audit row immediately so it doesn't haunt the health
            # check as an open supervisor session.
            audit.write({
                'ended_at': fields.Datetime.now(),
                'notes': f'handler_refused action={action} channel={channel}',
            })
            return {'success': False,
                    'error': _('Action %(a)s not available on %(c)s.',
                               a=action, c=channel)}

        # Voice handler returns the Twilio supervisor CallSid; bind to
        # audit so the Twilio supervisor_status webhook can close the
        # row on hangup.
        sid = result if isinstance(result, str) else None
        if sid:
            audit.write({'supervisor_call_sid': sid})

        # Activity transition for the supervisor.
        activity_ref = _ACTION_TO_ACTIVITY_REF[action]
        activity = request.env.ref(activity_ref, raise_if_not_found=False)
        if activity:
            try:
                supervisor.set_activity(activity.id)
            except (UserError, ValidationError) as e:
                # Roll back the participant — leaving the supervisor
                # on the call without a corresponding activity transition
                # violates I12 (no silent supervisor presence).
                _logger.warning(
                    '[supervisor] event=supervisor_activity_failed '
                    'supervisor_id=%s activity_ref=%s err=%s',
                    supervisor.id, activity_ref, e)
                self._rollback_participant(task, sid)
                audit.write({
                    'ended_at': fields.Datetime.now(),
                    'notes': 'activity_failed_rollback',
                })
                return {'success': False, 'error': str(e)}
            except Exception as e:
                # Typed clauses above; this is the unexpected-failure
                # backstop. Same rollback contract.
                _logger.exception(
                    '[supervisor] event=supervisor_activity_unexpected '
                    'supervisor_id=%s activity_ref=%s',
                    supervisor.id, activity_ref)
                self._rollback_participant(task, sid)
                audit.write({
                    'ended_at': fields.Datetime.now(),
                    'notes': f'activity_failed_unexpected: {str(e)[:160]}',
                })
                return {'success': False, 'error': _INTERNAL_ERROR}

        return {
            'success': True,
            'audit_id': audit.id,
            'supervisor_call_sid': sid,
            'action': action,
        }

    # ------------------------------------------------------------------
    # Routes — one per action, all auth='user', jsonrpc per Odoo 19.
    # ------------------------------------------------------------------

    @http.route('/connect_enqueue/supervisor/monitor',
                type='jsonrpc', auth='user')
    def monitor(self, task_id):
        return self._do_supervisor_action(task_id, 'monitor')

    @http.route('/connect_enqueue/supervisor/coach',
                type='jsonrpc', auth='user')
    def coach(self, task_id):
        return self._do_supervisor_action(task_id, 'coach')

    @http.route('/connect_enqueue/supervisor/barge',
                type='jsonrpc', auth='user')
    def barge(self, task_id):
        return self._do_supervisor_action(task_id, 'barge')
