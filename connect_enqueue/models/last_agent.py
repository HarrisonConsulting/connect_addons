# -*- coding: utf-8 -*-
"""Last-agent-routing — soft preference inside _rank_candidates.

When ``task.queue_id.workflow_id.prefer_last_agent_within_days > 0``
and a recent ``connect.task`` exists for the same caller (matched by
``caller_partner_id`` first, then ``caller_number``) within the
configured window AND its ``last_agent_id`` is currently among the
``candidates`` recordset, the dispatcher promotes that agent to the
head of the ranked list. Otherwise the regular strategy ordering
applies.

Edge cases:
  - Last agent logged out / Offline → ``_candidate_agents_for_task`` has
    already filtered them out, so they won't appear in `candidates` and
    we fall back silently.
  - Skill mismatch → same; the candidate list is post-skill-filter.
  - Multiple recent tasks → most recent wins (limit=1, order DESC).
"""

import logging
from datetime import timedelta

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


class ConnectDispatcherLastAgent(models.AbstractModel):
    """Extension of :class:`connect.dispatcher` with a last-agent
    preference layered onto :meth:`_rank_candidates`.

    Implementation pattern: override `_rank_candidates`, call super to
    get the base-strategy ranking, then promote the last-agent if
    applicable. Soft preference — never blocks dispatch.
    """
    _inherit = 'connect.dispatcher'

    @api.model
    def _rank_candidates(self, candidates, task):
        ranked = super()._rank_candidates(candidates, task)
        if not ranked or not task or not task.queue_id:
            return ranked
        wf = task.queue_id.workflow_id
        days = (wf.prefer_last_agent_within_days
                if wf and wf.prefer_last_agent_within_days else 0)
        if days <= 0:
            return ranked
        last_agent = self._lookup_last_agent(task, days)
        if not last_agent:
            return ranked
        # Promote only if the last agent is among the ranked candidates
        # (eligibility/capacity already validated by upstream filters).
        candidate_set = set(a.id for a in ranked)
        if last_agent.id not in candidate_set:
            return ranked
        # Already at the head? No-op (avoid log noise).
        if ranked[0].id == last_agent.id:
            return ranked
        promoted = [a for a in ranked if a.id == last_agent.id]
        rest = [a for a in ranked if a.id != last_agent.id]
        # Aggregate INFO at promotion site (only on observable state change).
        _logger.info(
            '[dispatcher] event=last_agent_pref task_id=%s agent_id=%s '
            'window_days=%s', task.id, last_agent.id, days)
        return promoted + rest

    @api.model
    def _lookup_last_agent(self, task, days):
        """Find the most recent agent who handled this caller (any queue).

        Match priority:
          1. ``caller_partner_id`` (more reliable; survives caller-id spoofing).
          2. ``caller_number`` fallback when partner is unknown.

        The queue filter is intentionally absent — the last-agent preference
        is caller-scoped, NOT queue-scoped. We still verify the candidate is
        currently assigned (via ``connect.agent.queue``) to the task's queue;
        otherwise the promotion is a no-op (and the upstream candidate filter
        would have removed them anyway). Returns a :class:`connect.agent`
        recordset (possibly empty).
        """
        if not task:
            return self.env['connect.agent']
        Task = self.env['connect.task'].sudo()
        cutoff = fields.Datetime.now() - timedelta(days=days)
        domain = [
            ('last_agent_id', '!=', False),
            ('assigned_at', '>=', cutoff),
            ('id', '!=', task.id),
        ]
        if task.caller_partner_id:
            domain.append(('caller_partner_id', '=',
                           task.caller_partner_id.id))
        elif task.caller_number:
            domain.append(('caller_number', '=', task.caller_number))
        else:
            return self.env['connect.agent']
        last = Task.search(domain, order='assigned_at desc', limit=1)
        if not last or not last.last_agent_id:
            return self.env['connect.agent']
        # Confirm the recovered agent is currently assigned to THIS task's
        # queue. Without this guard, _rank_candidates promotion would be
        # silently bypassed (because the agent isn't in ``candidates``);
        # with it, the helper returns empty when the caller's prior agent
        # is no longer eligible — which lets the caller log site read
        # "no_match" cleanly.
        on_queue = self.env['connect.agent.queue'].sudo().search_count([
            ('agent_id', '=', last.last_agent_id.id),
            ('queue_id', '=', task.queue_id.id),
            ('enabled', '=', True),
        ])
        if not on_queue:
            return self.env['connect.agent']
        return last.last_agent_id
