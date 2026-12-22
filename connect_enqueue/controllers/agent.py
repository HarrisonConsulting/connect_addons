# -*- coding: utf-8 -*-
"""Activity-toggle controller for the softphone widget.

The frontend OWL component calls these jsonrpc routes; the bus channel
('connect.agent', agent_id) carries activity_changed events back.

Error handling: UserError / ValidationError are intentionally surfaced to
the client (operator-facing messages such as "ACW requires a disposition").
Anything else is logged with a traceback and returned as a generic
"internal error" so internals (SQL, ORM stack frames, file paths) never
leak through the JSON-RPC envelope.
"""

import logging

from odoo import _, http
from odoo.exceptions import UserError, ValidationError
from odoo.http import request

_logger = logging.getLogger(__name__)

_INTERNAL_ERROR = 'An internal error occurred. Please try again or contact support.'


def caller_owns_task(task):
    """Whether the current Odoo user is the agent who holds this task.

    Authorization for the agent self-service action routes (chat resolve,
    email accept/close/link): the acting user must be the task's assigned or
    last agent, or hold its current reservation. Without this, ``auth='user'``
    alone lets any logged-in user act on any task by id (IDOR) — which matters
    now that external portal agents can reach these routes.
    """
    if not task:
        return False
    agent = request.env['connect.agent'].sudo().search(
        [('user_id', '=', request.env.user.id)], limit=1)
    if not agent:
        return False
    res = task.current_reservation_id
    return bool(
        task.assigned_agent_id == agent
        or task.last_agent_id == agent
        or (res and res.agent_id == agent)
    )


class ConnectAgentController(http.Controller):

    def _resolve_agent(self):
        """Locate the connect.agent for the current Odoo user.

        Returns the recordset (possibly empty). The agent is found via
        the chain res.users.id -> connect.user.user -> connect.agent.user_id.
        """
        return request.env['connect.agent'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1)

    @http.route('/connect_enqueue/agent/set_activity',
                type='jsonrpc', auth='user')
    def set_activity(self, activity_id, reason_id=None):
        """Change the agent's activity.

        Returns {success, activity_id, log_id} on success or
        {success: False, error: str} on failure.
        """
        agent = self._resolve_agent()
        if not agent:
            return {'success': False,
                    'error': _('No agent registered for this user')}

        # Resolve the target activity and (optional) reason; validate
        # ownership of the reason here so we don't have to re-validate
        # downstream. _apply_transition also re-checks defensively.
        activity = request.env['connect.agent.activity'].sudo().browse(
            int(activity_id))
        if not activity.exists():
            return {'success': False, 'error': _('Unknown activity')}

        reason = False
        if reason_id:
            reason = request.env['connect.agent.activity.reason'].sudo() \
                .browse(int(reason_id))
            if not reason.exists():
                return {'success': False,
                        'error': _('Unknown reason code')}
            # Defend against clients posting a reason that belongs to a
            # different activity. The model layer also enforces this, but
            # rejecting at the controller avoids spending a transaction.
            if reason.activity_id != activity:
                return {'success': False,
                        'error': _('Reason does not belong to this activity.')}

        try:
            log = agent.set_activity(activity.id, reason=reason or None)
        except (UserError, ValidationError) as e:
            return {'success': False, 'error': str(e)}
        except Exception:
            _logger.exception(
                'set_activity failed for agent %s -> activity %s',
                agent.id, activity_id)
            return {'success': False, 'error': _INTERNAL_ERROR}
        return {
            'success': True,
            'activity_id': activity.id,
            'log_id': log.id,
        }

    @http.route('/connect_enqueue/agent/extend_acw',
                type='jsonrpc', auth='user')
    def extend_acw(self, seconds=30):
        """Extend ACW by re-entering it with a fresh started_at.

        Cleanest semantics: close the current ACW log and open a new one
        with the same disposition. Re-uses set_activity so the advisory
        lock and dual-write paths are exercised consistently.

        S7 / B15 note: queue_job's identity_key dedups PENDING jobs only.
        The prior auto-transition job survives extension; when it fires it
        sees current_log_id != log_id and no-ops via _maybe_auto_transition.
        Each extension therefore leaks one already-pending eta'd job until
        it dequeues. The reconciler is the at-least-once safety net if a
        runner outage strands the new job.
        """
        agent = self._resolve_agent()
        if not agent:
            return {'success': False,
                    'error': _('No agent registered for this user')}
        if not agent.activity_id or agent.activity_id.category != 'busy' \
                or not agent.activity_id.timeout_seconds:
            return {'success': False,
                    'error': _('Not currently in a timed busy state')}
        # Re-enter same activity with same reason; set_activity closes the
        # old log and opens a new one with a fresh started_at.
        reason = agent.current_log_id.reason_id \
            if agent.current_log_id else False
        try:
            log = agent.set_activity(
                agent.activity_id.id,
                reason=reason or None,
                source='manual',
            )
        except (UserError, ValidationError) as e:
            return {'success': False, 'error': str(e)}
        except Exception:
            _logger.exception('extend_acw failed for agent %s', agent.id)
            return {'success': False, 'error': _INTERNAL_ERROR}
        return {'success': True, 'log_id': log.id}

    @http.route('/connect_enqueue/agent/state',
                type='jsonrpc', auth='user')
    def state(self):
        """Initial state payload for the softphone widget.

        Returns the agent's id, current activity, and the catalog of
        activities + per-activity reasons it can transition into.
        """
        agent = self._resolve_agent()
        if not agent:
            return {'success': False,
                    'error': _('No agent registered for this user')}
        try:
            activities = request.env['connect.agent.activity'].sudo().search([])
            catalog = []
            for act in activities:
                catalog.append({
                    'id': act.id,
                    'name': act.name,
                    'category': act.category,
                    # The catalog carries EVERY active status, because the
                    # widget resolves the agent's current status out of it.
                    # agent_selectable is what narrows it to the buttons an
                    # agent may actually press.
                    'agent_selectable': act.agent_selectable,
                    'requires_reason': act.requires_reason,
                    'timeout_seconds': act.timeout_seconds,
                    'color': act.color,
                    'icon': act.icon,
                    'reasons': [
                        {'id': r.id, 'code': r.code, 'name': r.name}
                        for r in act.reason_ids
                    ],
                })
        except Exception:
            _logger.exception('state lookup failed for agent %s', agent.id)
            return {'success': False, 'error': _INTERNAL_ERROR}
        return {
            'success': True,
            'agent_id': agent.id,
            'activity_id': agent.activity_id.id if agent.activity_id else None,
            'activity_name': agent.activity_id.name if agent.activity_id else None,
            'started_at': agent.activity_changed_at.isoformat() + 'Z'
                if agent.activity_changed_at else None,
            'reason_id': agent.current_log_id.reason_id.id
                if agent.current_log_id and agent.current_log_id.reason_id else None,
            'catalog': catalog,
        }
