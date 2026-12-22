# -*- coding: utf-8 -*-
"""connect.dispatcher — AbstractModel for the task dispatcher.

Two entry points converge on `_offer_reservation`:

    dispatch_task(task)        — task-push, called from connect.task.create
    dispatch_for_agent(agent)  — agent-pull, called from _apply_transition
                                 postcommit when agent transitions to Ready

The reservation IS the dispatch contract. Acceptance is the only path to
Talking (invariant I7); refusal/timeout transitions the agent back to
Ready and re-dispatches the task to the next-best agent.

Strategy `ring_all` offers parallel reservations to every eligible agent;
all agent legs dial into the same per-task Conference room and the first
agent to join (via _accept's atomic task claim) wins. The losing
reservations are revoked and their Twilio legs canceled. Other strategies
offer a single agent at a time.
"""

import logging
import random
from datetime import timedelta
from urllib.parse import urljoin

import psycopg2

from odoo import _, api, fields, models

from odoo.addons.connect_pbx.tools import reraise_if_concurrency_retry

from .agent import LOCK_NS
from .log_utils import sanitize_payload

_logger = logging.getLogger(__name__)


# Backwards-compatible alias for `from .dispatcher import _sanitize_payload`
# imports in tests and external callers. The canonical implementation
# lives in models/log_utils.sanitize_payload.
_sanitize_payload = sanitize_payload


class ConnectDispatcher(models.AbstractModel):
    _name = 'connect.dispatcher'
    _description = 'Connect Task Dispatcher'

    # ------------------------------------------------------------------
    # Entry points
    # ------------------------------------------------------------------

    @api.model
    def dispatch_task(self, task):
        """Task-push entry point. Called from connect.task post-create
        and from reservation close (re-dispatch).

        Runs the workflow rule engine BEFORE offering. Sets
        effective_priority, priority_trace, applies interflow side-effects.
        Engine errors are logged but never block the dispatch.

        Refuses dispatch when ``task.queue_id.is_open()`` is False — the
        task transitions to ``failed`` with ``failure_reason='queue_closed'``
        and the IVR plays a closed message.
        """
        task.ensure_one()
        if task.state != 'pending':
            _logger.debug(
                '[dispatcher] event=dispatch_skip task_id=%s state=%s',
                task.id, task.state)
            return False

        # Agent-hunt cap. Redispatch is a cycle (reservation timeout -> task
        # back to pending -> here) with no natural terminator, so the ceiling
        # has to be enforced on the way IN. _stop_exhausted_hunt runs the
        # queue's overflow action and takes the task out of the pending pool.
        if task.hunt_exhausted_at:
            _logger.info(
                '[dispatcher] event=dispatch_skip task_id=%s '
                'reason=hunt_exhausted', task.id)
            return False
        exhausted = task._hunt_exhausted_reason()
        if exhausted:
            task._stop_exhausted_hunt(exhausted)
            return False

        # Schedule gate. is_open() is True when no schedule is attached
        # or when any active period matches now().
        try:
            queue_open = task.queue_id.is_open()
        except Exception:
            _logger.exception(
                '[dispatcher] event=is_open_check_failed task_id=%s',
                task.id)
            queue_open = True  # fail-open: never block dispatch on a check error
        if not queue_open:
            _logger.info(
                '[dispatcher] event=queue_closed queue_id=%s task_id=%s',
                task.queue_id.id, task.id)
            try:
                task.write({'state': 'failed'})
            except Exception as exc:
                reraise_if_concurrency_retry(exc)
                _logger.exception(
                    '[dispatcher] event=queue_closed_write_failed '
                    'task_id=%s', task.id)
            return False

        # Workflow rule engine. Side-effects (interflow) may change
        # task.queue_id; re-fetch candidates from the resulting queue.
        try:
            self.env['connect.workflow'].apply_workflow_to_task(task)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[dispatcher] event=workflow_eval_failed task_id=%s',
                task.id)

        candidates = self._candidate_agents_for_task(task)
        if not candidates:
            _logger.info(
                '[dispatcher] event=dispatch task_id=%s queue_id=%s '
                'path=push candidate_count=0 chosen_agent_id=None '
                'reason=no_candidates',
                task.id, task.queue_id.id)
            # Zero-candidate hunt stop (A-02). Checked here — and ONLY
            # here — because it must fire while the set is verifiably
            # empty right now: _candidate_agents_for_task has just run and
            # maintained the candidates_empty_since clock, so a queue that
            # was about to ring someone (clock cleared a moment ago, or
            # emptiness caused by busy agents) can never trip it. The
            # never-offered task reaches this branch on every pending
            # sweep, which is what makes the stop reachable for a caller
            # who has had no offer, no counter movement and no other stop.
            drought = task._candidate_drought_reason()
            if drought:
                task._stop_exhausted_hunt(drought)
            return False

        ranked = self._rank_candidates(candidates, task)
        if not ranked:
            _logger.info(
                '[dispatcher] event=dispatch task_id=%s queue_id=%s '
                'path=push candidate_count=%s chosen_agent_id=None '
                'reason=no_rank',
                task.id, task.queue_id.id, len(candidates))
            return False

        # Unchanged-candidate-set backoff (F-02 / B-04 part 3). Redispatch
        # is a closed cycle — offer, leg dies, reservation closes, task back
        # to pending, here again — with nothing in it that notices it is
        # going round. Task 814 went round it 50 times in 2m31s, logging
        # candidate_count=1 every single time: the dispatcher kept handing
        # the task back to the one candidate it had just been handed back
        # from. The cooldown above is the specific fix for the unreachable
        # case; this is the general floor, and it catches the cases the
        # cooldown does not classify.
        #
        # Deferring is safe: the task keeps state='pending' with no open
        # reservation, which is exactly what _cron_dispatch_pending_tasks
        # sweeps. Nothing is dropped, it is only slowed down.
        now = fields.Datetime.now()
        # `ranked` is a LIST of agent records, not a recordset (see
        # _rank_candidates' docstring) — sort the ids, not the list, so the
        # key is order-independent and comparable across dispatches.
        candidate_key = ','.join(str(i) for i in sorted(a.id for a in ranked))
        backoff = task.queue_id.redispatch_backoff_seconds or 0
        if (backoff > 0 and task.last_dispatch_at
                and task.last_candidate_key == candidate_key
                and (now - task.last_dispatch_at).total_seconds() < backoff):
            _logger.info(
                '[dispatcher] event=dispatch task_id=%s queue_id=%s '
                'path=push candidate_count=%s chosen_agent_id=None '
                'reason=backoff_unchanged_candidates backoff_seconds=%s',
                task.id, task.queue_id.id, len(ranked), backoff)
            return False
        # Recorded before offering, so a dispatch that then fails still
        # counts as an attempt against this candidate set.
        task.write({
            'last_dispatch_at': now,
            'last_candidate_key': candidate_key,
        })
        # Flushed HERE, deliberately, for the same reason reservation._close
        # flushes at a controlled point: this is a write to the shared task
        # row, and the ring_all fan-out below enters a savepoint per offer.
        # _FlushingSavepoint flushes BEFORE issuing SAVEPOINT
        # (odoo/sql_db.py), so a conflict on this write would be raised at
        # the savepoint entry with nothing to roll back to, be swallowed by
        # the fan-out's best-effort `except Exception`, and leave the
        # transaction aborted for the next read to re-raise as a
        # non-retryable 25P02.
        self.env.flush_all()

        # ring_all: fan out parallel offers to every eligible agent. All
        # agent legs dial into the same per-task conference; the first to
        # join wins (reservation._accept's atomic task claim) and the rest
        # are revoked + their legs canceled.
        if self._ring_all_applies(task):
            _logger.info(
                '[dispatcher] event=dispatch task_id=%s queue_id=%s '
                'path=push strategy=ring_all candidate_count=%s '
                'reason=offering_all',
                task.id, task.queue_id.id, len(ranked))
            offered_any = False
            for agent in ranked:
                try:
                    with self.env.cr.savepoint():
                        if self._offer_reservation(task, agent):
                            offered_any = True
                except Exception:
                    # Best-effort fan-out: the per-item savepoint rolls back a
                    # single failed offer so one agent's conflict can't poison
                    # the offers to its peers; the reconciler/redispatch recovers
                    # the skipped agent.
                    _logger.exception(
                        '[dispatcher] event=ring_all_offer_failed '
                        'task_id=%s agent_id=%s', task.id, agent.id)
            return offered_any

        agent = ranked[0]
        _logger.info(
            '[dispatcher] event=dispatch task_id=%s queue_id=%s path=push '
            'candidate_count=%s chosen_agent_id=%s reason=offering',
            task.id, task.queue_id.id, len(candidates), agent.id)
        return self._offer_reservation(task, agent)

    @api.model
    def _cron_dispatch_pending_tasks(self):
        """At-least-once safety net for tasks left waiting with nobody dialing.

        Both live dispatch paths are event-driven: task-push fires from
        connect.task.create, agent-pull fires from _apply_transition's
        postcommit when an agent goes Ready. A task enqueued while every
        agent was away depends entirely on that postcommit, and anything
        that drops it — a lost callback, a worker restart mid-request, an
        agent whose Ready transition raced the enqueue — strands the caller
        in 'pending' with no reservation and no retry. Nothing else in the
        system re-examines a pending task: the reservation reconciler only
        sweeps reservations that already exist.

        This sweep is that retry. It re-offers pending tasks that hold no
        open reservation, oldest and highest-priority first. Tasks past the
        agent-hunt cap are terminated by dispatch_task rather than re-offered,
        so this doubles as the janitor for tasks whose caller is long gone.
        """
        Task = self.env['connect.task'].sudo()
        limit = int(self.env['ir.config_parameter'].sudo().get_param(
            'connect_enqueue.pending_sweep_batch', '100'))
        candidates = Task.search([
            ('state', '=', 'pending'),
            ('hunt_exhausted_at', '=', False),
        ], order='effective_priority desc, entered_at, id', limit=limit)
        # A pending task should never hold an open reservation (offering
        # writes state='offered'), but filter defensively rather than race a
        # live offer. Done in Python: a dotted one2many domain would read as
        # "has SOME reservation not in those states", not "has NONE in them".
        candidates = candidates.filtered(
            lambda t: not t.reservation_ids.filtered(
                lambda r: r.state in ('offered', 'accepted')))
        dispatched = 0
        for task in candidates:
            try:
                with self.env.cr.savepoint():
                    if self.dispatch_task(task):
                        dispatched += 1
            except Exception:
                _logger.exception(
                    '[dispatcher] event=pending_sweep_failed task_id=%s',
                    task.id)
        try:
            with self.env.cr.savepoint():
                self.env['ir.config_parameter'].sudo().set_param(
                    'connect_enqueue.pending_sweep_last_run',
                    fields.Datetime.now().isoformat())
        except Exception:
            _logger.exception('[dispatcher] event=pending_sweep_heartbeat_failed')
        if candidates:
            _logger.info(
                '[dispatcher] event=pending_sweep candidates=%s dispatched=%s',
                len(candidates), dispatched)
        return dispatched

    @api.model
    def dispatch_for_agent(self, agent):
        """Agent-pull entry point. Called from _apply_transition postcommit
        when an agent transitions to Ready.

        S1: claim the chosen task with `FOR UPDATE SKIP LOCKED` so two
        agents transitioning Ready simultaneously cannot race onto the
        same task. The advisory lock in `_offer_reservation` only
        serializes per-agent; the task row itself needs row-level
        protection. Precedent: the OCA queue_job runner uses the same
        pattern for job dequeue.
        """
        agent.ensure_one()
        # sudo() this read: _dispatch_after_commit (agent.py) opens the
        # postcommit cursor with `uid=self.env.uid`, which drops the sudo
        # context of the caller. When the transition is webhook-driven,
        # that uid's only group is connect.group_webhook, which
        # (unlike connect.agent.activity.log) is not granted read on
        # connect.agent.activity — see security/ir.model.access.csv. This
        # is an internal engine state check, not a user-facing query, so
        # sudo() is correct here and also covers any other minimal-
        # privilege uid that reaches this code path.
        activity = agent.activity_id.sudo()
        if not activity or not activity.can_be_assigned:
            _logger.debug(
                '[dispatcher] event=pull_skip agent_id=%s activity=%s',
                agent.id,
                activity.name if activity else None)
            return False

        # Resolve the queue ids this agent is enabled on.
        AQ = self.env['connect.agent.queue'].sudo()
        base_queue_ids = AQ.search([
            ('agent_id', '=', agent.id),
            ('enabled', '=', True),
        ]).mapped('queue_id').ids
        if not base_queue_ids:
            return False

        # Overflow expansion: tasks on OTHER queues whose rules currently
        # include any of the agent's base queues in
        # `additional_eligible_queue_ids` become eligible.
        eligible_queue_ids = self._eligible_queue_ids_for_agent(
            agent, base_queue_ids)

        Task = self.env['connect.task']
        # Walk pending tasks ordered by effective_priority DESC, entered_at
        # ASC, id ASC — claiming each row exclusively until we find one
        # this agent is eligible for AND has capacity for. Each iteration
        # runs `FOR UPDATE SKIP LOCKED` so a parallel transaction can't see
        # the same row. Within our own transaction, skip already-examined
        # rows by id-list (SKIP LOCKED ignores locks held by ourselves).
        seen_ids = []
        for _attempt in range(100):
            params = [list(eligible_queue_ids)]
            extra = ''
            if seen_ids:
                extra = ' AND id <> ALL(%s)'
                params.append(seen_ids)
            self.env.cr.execute(
                "SELECT id FROM connect_task "
                "WHERE state = 'pending' AND queue_id = ANY(%s)" + extra +
                " ORDER BY effective_priority DESC, entered_at, id "
                "LIMIT 1 FOR UPDATE SKIP LOCKED",
                params)
            row = self.env.cr.fetchone()
            if not row:
                _logger.info(
                    '[dispatcher] event=dispatch task_id=None queue_id=None '
                    'path=pull candidate_count=%s chosen_agent_id=%s '
                    'reason=no_eligible_task',
                    len(seen_ids), agent.id)
                return False
            seen_ids.append(row[0])
            task = Task.browse(row[0])
            # If task is on an overflow queue (not directly assigned to
            # the agent), confirm overflow eligibility per the rule engine.
            is_overflow = task.queue_id.id not in base_queue_ids
            if is_overflow:
                if not self._task_overflow_eligible_for(agent, task,
                                                        base_queue_ids):
                    continue
                _logger.info(
                    '[dispatcher] event=overflow_dispatch agent_id=%s '
                    'task_id=%s original_queue_id=%s '
                    'agent_assigned_queue_ids=%s',
                    agent.id, task.id, task.queue_id.id, base_queue_ids)
                try:
                    from .workflow import _bump_counter
                    _bump_counter('overflow_dispatches')
                except Exception:
                    pass
            else:
                if not self._agent_eligible_for_task(agent, task):
                    continue
            if not self._has_capacity(agent, task.task_channel):
                continue
            _logger.info(
                '[dispatcher] event=dispatch task_id=%s queue_id=%s '
                'path=pull chosen_agent_id=%s reason=offering '
                'effective_priority=%s',
                task.id, task.queue_id.id, agent.id,
                task.effective_priority)
            # Tell `_offer_reservation` whether this is an overflow
            # candidate so the lock re-check on `_agent_eligible_for_task`
            # can skip the queue-assignment requirement (overflow agents
            # are not directly on the task's queue).
            return self._offer_reservation(
                task, agent,
                overflow_eligible=is_overflow,
                overflow_base_queue_ids=base_queue_ids)
        return False

    @api.model
    def _eligible_queue_ids_for_agent(self, agent, base_queue_ids):
        """Expand the agent's eligible queue list with overflow.

        Walks active workflow rules; any rule whose
        `additional_eligible_queue_ids` includes one of the agent's base
        queues opens its workflow's queues to this agent. The per-task
        overflow condition is rechecked in `_task_overflow_eligible_for`
        so the eligibility list here is a superset; the check below
        filters per-task.
        """
        eligible = set(base_queue_ids)
        try:
            base_set = set(base_queue_ids)
            Rule = self.env['connect.workflow.rule'].sudo()
            # A disabled workflow MUST NOT contribute overflow eligibility:
            # the rule itself is `enabled=True` but a deactivated parent
            # workflow should suppress its whole rule set.
            # Odoo 19 supports the `any` operator for traversing M2M
            # relations to apply a sub-domain. Validated against
            # /mnt/odoo/19.0/odoo/odoo/orm/domains.py:82
            rules = Rule.search([
                ('enabled', '=', True),
                ('workflow_id.active', '=', True),
                ('additional_eligible_queue_ids', 'any',
                 [('id', 'in', list(base_set))]),
            ])
            for rule in rules:
                if rule.workflow_id and rule.workflow_id.queue_ids:
                    eligible.update(rule.workflow_id.queue_ids.ids)
        except Exception:
            _logger.exception(
                '[dispatcher] event=overflow_expand_failed agent_id=%s',
                agent.id)
        return list(eligible)

    @api.model
    def _task_overflow_eligible_for(self, agent, task, base_queue_ids):
        """Re-evaluate workflow rules for `task` to confirm overflow applies.

        Returns True iff some matched rule's `additional_eligible_queue_ids`
        currently overlaps the agent's base queues, AND the agent is
        otherwise eligible (skills, capacity).
        """
        try:
            wf = self.env['connect.workflow']
            virtuals = wf._virtual_field_context(task)
            wfs = wf._workflows_for_task(task)
            base_set = set(base_queue_ids)
            for w in wfs:
                for rule in w.rule_ids.sorted('sequence'):
                    if not rule.enabled:
                        continue
                    if not rule._matches(task, virtuals):
                        continue
                    if not rule.additional_eligible_queue_ids:
                        continue
                    if base_set & set(
                            rule.additional_eligible_queue_ids.ids):
                        # Skills + queue assignment: skip the queue-
                        # assignment check (overflow bypasses it) but
                        # keep skill gating.
                        if not self._agent_skills_match(agent, task):
                            return False
                        return True
        except Exception:
            _logger.exception(
                '[dispatcher] event=overflow_check_failed agent_id=%s '
                'task_id=%s', agent.id, task.id)
        return False

    @api.model
    def _agent_skills_match(self, agent, task):
        """Pure skill check (no queue-assignment requirement)."""
        activity = agent.activity_id.sudo()
        if not activity or not activity.can_be_assigned:
            return False
        now = fields.Datetime.now()
        # Same webhook-uid gap as the activity read above —
        # connect.agent.skill has no ACL row for connect.group_webhook
        # either. sudo() for the same reason: internal engine check, not a
        # user-facing query.
        agent_skills_by_id = {s.skill_id.id: s for s in agent.sudo().skill_ids}
        for req in task.required_skill_ids:
            s = agent_skills_by_id.get(req.skill_id.id)
            if not s:
                return False
            if s.expires_at and s.expires_at < now:
                return False
            if (s.level or '0') < (req.level_min or '1'):
                return False
        return True

    # ------------------------------------------------------------------
    # The lock-serialized core
    # ------------------------------------------------------------------

    @api.model
    def _offer_reservation(self, task, agent, overflow_eligible=False,
                           overflow_base_queue_ids=None):
        """Create a reservation, transition the agent to Reserved, dial.

        Order of operations is load-bearing:
          1. Acquire pg_advisory_xact_lock(LOCK_NS, agent.id) — serializes
             against concurrent transitions and other reservation offers.
          2. Re-check eligibility under lock (capacity, activity, no open
             reservation for this agent).
          3. INSERT the reservation row. The EXCLUDE constraint catches
             any race that slipped through (defense-in-depth).
          4. Update task state -> offered, link current_reservation_id.
          5. agent._apply_transition(activity_reserved) — does its own
             lock + log + bus + dual-write.
          6. _dial_agent_for_reservation — bridge or standard dial.
          7. Schedule the timeout via with_delay(eta=...).

        When the dispatcher reached us via an overflow path
        (`overflow_eligible=True`), the lock re-check must NOT require
        direct queue assignment — the whole point of overflow is that
        the agent is reachable for a queue they aren't directly on.
        """
        task.ensure_one()
        agent.ensure_one()

        # Belt-and-braces cap. dispatch_task checks this too, but the
        # agent-pull path (dispatch_for_agent) reaches us without passing
        # through it, and ring_all fans out many offers per dispatch. This
        # is the one place EVERY offer goes through, so it is where the
        # counter is kept and where an exhausted hunt is refused.
        if task.hunt_exhausted_at:
            _logger.info(
                '[dispatcher] event=offer_skip task_id=%s agent_id=%s '
                'reason=hunt_exhausted', task.id, agent.id)
            return False
        exhausted = task._hunt_exhausted_reason()
        if exhausted:
            task._stop_exhausted_hunt(exhausted)
            return False

        self.env.cr.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            (LOCK_NS, agent.id),
        )

        # Re-check eligibility under lock.
        if not self._agent_eligible_for_task(
                agent, task,
                overflow_eligible=overflow_eligible,
                overflow_base_queue_ids=overflow_base_queue_ids):
            _logger.info(
                '[dispatcher] event=offer_skip task_id=%s agent_id=%s '
                'reason=ineligible_under_lock',
                task.id, agent.id)
            return False
        if not self._has_capacity(agent, task.task_channel):
            _logger.info(
                '[dispatcher] event=offer_skip task_id=%s agent_id=%s '
                'reason=no_capacity',
                task.id, agent.id)
            return False

        queue = task.queue_id
        # Per-channel timeout override: chat / SMS / email need longer
        # offers than voice. Falls back to the scalar
        # ``reservation_timeout_seconds`` then to 30s.
        per_channel = getattr(
            queue, 'reservation_timeout_per_channel', None) or {}
        channel_key = task.task_channel or 'voice'
        timeout_seconds = (
            per_channel.get(channel_key)
            if isinstance(per_channel, dict) else None)
        if not timeout_seconds:
            timeout_seconds = queue.reservation_timeout_seconds or 30
        now = fields.Datetime.now()
        timeout_at = now + timedelta(seconds=timeout_seconds)

        try:
            with self.env.cr.savepoint():
                res = self.env['connect.task.reservation'].create({
                    'task_id': task.id,
                    'agent_id': agent.id,
                    'offered_at': now,
                    'timeout_at': timeout_at,
                })
        except Exception as exc:
            # A serialization failure on the INSERT (the hottest write-write
            # conflict point) must propagate so the framework retries — not be
            # swallowed into a return-False on a poisoned txn.
            reraise_if_concurrency_retry(exc)
            # Otherwise the EXCLUDE constraint fired: a race slipped through and
            # this agent already holds an offer for this task. The savepoint
            # rolled the failed INSERT back cleanly, so callers continue on a
            # healthy transaction.
            _logger.info(
                '[dispatcher] event=exclude_violation model=connect.task.reservation '
                'task_id=%s agent_id=%s', task.id, agent.id)
            return False

        task.write({
            'state': 'offered',
            'current_reservation_id': res.id,
            # Counted per OFFER, not per redispatch: under ring_all one
            # dispatch fans out an offer (and a dial) to every eligible
            # agent, and it is the dial legs — not the dispatches — that
            # the cap exists to bound.
            'dial_attempts': task.dial_attempts + 1,
        })

        # Advance the round-robin cursor only on successful claim. The
        # cursor is the index of THIS agent within the sorted-by-id list
        # of enabled agents on the queue.
        if queue and queue.strategy == 'round_robin':
            try:
                enabled_agents = (queue.agent_queue_ids
                                  .filtered(lambda aq: aq.enabled)
                                  .mapped('agent_id')
                                  .sorted(lambda a: a.id))
                if agent in enabled_agents:
                    idx = list(enabled_agents.ids).index(agent.id)
                    queue.write({'last_agent_index': idx})
            except Exception as exc:
                # The round-robin cursor is a hot shared queue row — its
                # serialization conflicts are exactly what queue_job should
                # retry, not silently drop.
                reraise_if_concurrency_retry(exc)
                _logger.exception(
                    '[dispatcher] event=rr_cursor_update_failed '
                    'queue_id=%s agent_id=%s',
                    queue.id if queue else None, agent.id)

        reserved = self.env.ref(
            'connect_enqueue.activity_reserved', raise_if_not_found=False)
        if reserved:
            try:
                agent._apply_transition(reserved.id, source='dispatch')
            except Exception as exc:
                reraise_if_concurrency_retry(exc)
                _logger.exception(
                    '[dispatcher] event=reserved_transition_failed '
                    'reservation_id=%s agent_id=%s', res.id, agent.id)

        # Bus emit on offer (postcommit) — supervisor live view.
        try:
            res._emit_reservation_bus('offered')
        except Exception:
            _logger.exception(
                '[dispatcher] event=offer_bus_emit_failed reservation_id=%s',
                res.id)

        _logger.info(
            '[reservation] event=res_offered reservation_id=%s task_id=%s '
            'agent_id=%s timeout_at=%s',
            res.id, task.id, agent.id, timeout_at.isoformat())

        # Defer the Twilio HTTP call out of the webhook response path.
        # Reservation row + agent Reserved transition are synchronous (so
        # the UNIQUE constraint protects the contract). The dial — which
        # can take seconds under Twilio API load — runs in a queue_job.
        # The reservation timeout cron + reconciler are the at-least-once
        # safety net for the case where the runner can't pick up the job.
        try:
            with_delay = getattr(res, 'with_delay', None)
            if with_delay:
                with_delay(
                    channel='root.twilio_queue',
                    identity_key=(
                        f'connect_enqueue.reservation.{res.id}.dial'),
                    eta=now,
                )._dial_agent_async()
            else:
                # No queue_job runner — dial inline as fallback.
                self._dial_agent_for_reservation(res)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[dispatcher] event=dial_schedule_failed '
                'reservation_id=%s', res.id)

        # Schedule the timeout job via queue_job. Idempotent identity_key
        # so retries don't double-schedule. The reconciler cron is the
        # at-least-once safety net for runner outages.
        try:
            with_delay = getattr(res, 'with_delay', None)
            if with_delay:
                with_delay(
                    channel='root.connect.dispatch.reservation',
                    identity_key=(
                        f'connect_enqueue.reservation.{res.id}.timeout'),
                    eta=timeout_at,
                )._maybe_timeout()
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[dispatcher] event=timeout_schedule_failed '
                'reservation_id=%s', res.id)

        return res

    # ------------------------------------------------------------------
    # Eligibility / capacity / skill matching
    # ------------------------------------------------------------------

    @api.model
    def _candidate_agents_for_task(self, task):
        """Return the recordset of eligible agents for `task`.

        Filters: queue assignment, activity (can_be_assigned), required
        skills, channel capacity.
        """
        task.ensure_one()
        queue = task.queue_id
        if not queue:
            return self.env['connect.agent']

        before = 0
        agents = queue.agent_queue_ids.filtered(
            lambda aq: aq.enabled).mapped('agent_id')
        before = len(agents)

        # Activity eligibility.
        eligible = agents.filtered(
            lambda a: a.activity_id and a.activity_id.can_be_assigned)
        _logger.debug(
            '[dispatcher] event=filter task_id=%s step=activity before=%s '
            'after=%s', task.id, before, len(eligible))
        before = len(eligible)

        # Skill gating.
        for req in task.required_skill_ids:
            level_min = req.level_min or '1'

            def _has_skill(agent, req_skill_id=req.skill_id.id,
                           min_level=level_min):
                now = fields.Datetime.now()
                for s in agent.skill_ids:
                    if s.skill_id.id != req_skill_id:
                        continue
                    if s.expires_at and s.expires_at < now:
                        continue
                    # Lex comparison works for single-digit levels.
                    if (s.level or '0') >= min_level:
                        return True
                return False
            eligible = eligible.filtered(_has_skill)
        _logger.debug(
            '[dispatcher] event=filter task_id=%s step=skill before=%s '
            'after=%s', task.id, before, len(eligible))
        before = len(eligible)

        # Capacity gating: single GROUP BY for current load across all
        # candidate agents instead of N per-agent search_count round-trips.
        # The single-agent ``_has_capacity`` is still the correctness path
        # inside the per-agent advisory lock recheck.
        # `capacity_dropped` (how many agents THIS filter removes) feeds
        # the dead-air clock below: an agent dropped here is busy serving
        # someone and will come back, so emptiness he causes is a normal
        # wait, not dead air.
        staffed_before_capacity = before
        chan = task.task_channel or 'voice'
        load_by_agent = self._bulk_capacity_load(eligible.ids, chan)

        def _has_capacity_bulk(agent):
            cap = agent.channel_capacity_ids.filtered(
                lambda c: c.channel == chan)
            if not cap:
                return False
            max_concurrent = cap[0].max_concurrent or 0
            if max_concurrent <= 0:
                return False
            return load_by_agent.get(agent.id, 0) < max_concurrent

        eligible = eligible.filtered(_has_capacity_bulk)
        _logger.debug(
            '[dispatcher] event=filter task_id=%s step=capacity before=%s '
            'after=%s', task.id, before, len(eligible))
        capacity_dropped = staffed_before_capacity - len(eligible)
        before = len(eligible)

        # Unreachable cooldown. Deliberately the LAST filter so the log line
        # below can distinguish "nobody is staffed" (before == 0) from
        # "everyone who is staffed just failed to ring" (before > 0,
        # after == 0) — two very different operational problems that both
        # used to surface as candidate_count=0.
        cooling = self._agents_in_unreachable_cooldown(eligible.ids, queue)
        if cooling:
            eligible = eligible.filtered(lambda a: a.id not in cooling)
            _logger.info(
                '[dispatcher] event=filter task_id=%s step=unreachable_cooldown '
                'before=%s after=%s cooling_agent_ids=%s',
                task.id, before, len(eligible), sorted(cooling))
            if not eligible:
                # Not stranded: the task stays 'pending' and the pending
                # sweep re-examines it once the cooldown expires. A task
                # with prior unreachable offers is already counting toward
                # the 'endpoints_unreachable' hunt stop (attempt cap plus
                # the max_unreachable_hold_seconds time cap). A task that
                # was NEVER offered advances no counter at all — that is
                # exactly what the candidates_empty_since clock maintained
                # below covers (zero_candidate_overflow_seconds, checked
                # in dispatch_task's empty-set branch). This log line is
                # the operational signal for "the queue is staffed but
                # nothing is reachable".
                _logger.warning(
                    '[dispatcher] event=all_candidates_cooling task_id=%s '
                    'queue_id=%s cooling=%s unreachable_attempts=%s',
                    task.id, queue.id, len(cooling),
                    task.unreachable_attempts)

        # Dead-air clock (A-02). Maintained HERE, at the single point every
        # push dispatch flows through, so it is stamped for a task that has
        # never been offered — the case none of the counter-gated hunt
        # stops can see. The write is guarded (only on state change), and
        # dispatch_task returns straight after the empty branch, so no
        # savepoint is entered on a dirty task row.
        task._note_candidate_drought(
            has_candidates=bool(eligible),
            capacity_dropped=capacity_dropped)

        return eligible

    @api.model
    def _agent_eligible_for_task(self, agent, task, overflow_eligible=False,
                                 overflow_base_queue_ids=None):
        """Per-agent eligibility check used by both entry points.

        B3: when called from the overflow dispatch path, the agent is
        intentionally NOT on `task.queue_id`; the queue-assignment
        check is replaced with a workflow-rule recheck against the
        agent's own (base) queues.
        """
        # Agent.activity_id / agent.skill_ids / connect.agent.queue
        # membership are all internal engine reads with no ACL row for
        # connect.group_webhook (only agent.activity.log got one).
        # sudo() them for the same reason as dispatch_for_agent's own guard
        # — this is the same pull-path call graph, just one level deeper,
        # and was equally unreachable for the webhook uid before now.
        activity = agent.activity_id.sudo()
        if not activity or not activity.can_be_assigned:
            return False
        # Unreachable cooldown (F-02). Checked here as well as during
        # candidate-set construction because this method is the ONLY gate
        # the agent-pull path passes through: _close transitions an agent
        # whose leg just failed back to Ready, whose postcommit fires
        # dispatch_for_agent, which would otherwise re-claim the same task
        # immediately — the pull-side half of the same redial loop.
        if self._agent_in_unreachable_cooldown(agent, task.queue_id):
            _logger.info(
                '[dispatcher] event=offer_skip task_id=%s agent_id=%s '
                'reason=unreachable_cooldown', task.id, agent.id)
            return False
        # Skill check.
        now = fields.Datetime.now()
        agent_skills_by_id = {s.skill_id.id: s for s in agent.sudo().skill_ids}
        for req in task.required_skill_ids:
            s = agent_skills_by_id.get(req.skill_id.id)
            if not s:
                return False
            if s.expires_at and s.expires_at < now:
                return False
            if (s.level or '0') < (req.level_min or '1'):
                return False
        if overflow_eligible:
            # Confirm the rule still says this agent is overflow-eligible
            # at the time of the lock re-check. `overflow_base_queue_ids`
            # was computed before the lock; reuse it to avoid another
            # agent_queue search inside the lock.
            base = overflow_base_queue_ids
            if base is None:
                base = self.env['connect.agent.queue'].sudo().search([
                    ('agent_id', '=', agent.id),
                    ('enabled', '=', True),
                ]).mapped('queue_id').ids
            return self._task_overflow_eligible_for(agent, task, base)
        # Queue assignment check (non-overflow path).
        on_queue = self.env['connect.agent.queue'].sudo().search_count([
            ('agent_id', '=', agent.id),
            ('queue_id', '=', task.queue_id.id),
            ('enabled', '=', True),
        ])
        if not on_queue:
            return False
        return True

    # ------------------------------------------------------------------
    # Unreachable-endpoint cooldown (F-02 / B-04 part 2)
    # ------------------------------------------------------------------
    # Task 814 in production: 50 reservations against ONE agent in 2m31s,
    # every dispatch logging candidate_count=1, every agent leg dying in
    # about a second, every reservation a distinct agent_call_sid and so a
    # real billable Twilio dial. The dispatcher had no reason not to hand
    # the task straight back to the only candidate it had, because nothing
    # recorded that the candidate had just failed to ring.
    #
    # The cooldown is read from connect_task_reservation rather than kept as
    # state on connect_agent on purpose. The agent row is one of the hottest
    # rows in the schema (every activity transition writes it, under the
    # per-agent advisory lock), and connect_user is already generating ~22k
    # serialization failures a fortnight from exactly that kind of
    # heartbeat write. The reservation table already carries the
    # (agent_id, outcome, closed_at) index this query is shaped for, so the
    # read is an index-only scan and adds no write contention at all.
    # ------------------------------------------------------------------

    @api.model
    def _unreachable_cooldown_cutoff(self, queue):
        """Return the closed_at cutoff for the cooldown, or None when the
        queue disables it."""
        seconds = (queue.unreachable_cooldown_seconds if queue else 0) or 0
        if seconds <= 0:
            return None
        return fields.Datetime.now() - timedelta(seconds=seconds)

    @api.model
    def _agents_in_unreachable_cooldown(self, agent_ids, queue):
        """Bulk form: return the subset of ``agent_ids`` that closed an
        'unreachable' reservation inside the cooldown window."""
        cutoff = self._unreachable_cooldown_cutoff(queue)
        if not cutoff or not agent_ids:
            return set()
        self.env.cr.execute("""
            SELECT DISTINCT agent_id
              FROM connect_task_reservation
             WHERE agent_id = ANY(%s)
               AND outcome = 'unreachable'
               AND closed_at >= %s
        """, [list(agent_ids), cutoff])
        return {row[0] for row in self.env.cr.fetchall()}

    @api.model
    def _agent_in_unreachable_cooldown(self, agent, queue):
        """Single-agent form, used by the lock-time re-check and the
        agent-pull path (where there is no candidate set to filter)."""
        cutoff = self._unreachable_cooldown_cutoff(queue)
        if not cutoff:
            return False
        return bool(self.env['connect.task.reservation'].sudo().search_count([
            ('agent_id', '=', agent.id),
            ('outcome', '=', 'unreachable'),
            ('closed_at', '>=', cutoff),
        ]))

    @api.model
    def _has_capacity(self, agent, task_channel):
        """Capacity gate. Returns True if agent has room on the channel
        for one more concurrent task.

        Uses the denormalized ``channel`` column on
        ``connect.task.reservation`` instead of joining through
        ``task_id.task_channel``. Backed by the ``(agent_id, channel,
        state)`` index; the hot path is an index-only scan.

        Single-agent path: kept for the dispatcher's lock-time recheck
        (correctness). Bulk filtering during candidate-set construction
        goes through ``_bulk_capacity_load``.
        """
        # Connect.agent.channel.capacity has no ACL row for
        # connect.group_webhook either — same internal-engine-read
        # sudo() as the activity/skill/queue checks above.
        cap = agent.sudo().channel_capacity_ids.filtered(
            lambda c: c.channel == (task_channel or 'voice'))
        if not cap:
            return False
        max_concurrent = cap[0].max_concurrent or 0
        if max_concurrent <= 0:
            return False
        current_load = self.env['connect.task.reservation'].search_count([
            ('agent_id', '=', agent.id),
            ('channel', '=', task_channel or 'voice'),
            ('state', 'in', ('offered', 'accepted')),
        ])
        return current_load < max_concurrent

    @api.model
    def _bulk_capacity_load(self, agent_ids, channel):
        """Single GROUP BY query returning the current open-reservation
        count for each (agent_id, channel) pair.

        Replaces N per-agent ``search_count`` round-trips during
        ``_candidate_agents_for_task``. Backed by the
        ``(agent_id, channel, state)`` index.

        Returns ``{agent_id: count}`` for agents that currently hold at
        least one open reservation on the channel; agents with zero load
        are absent from the dict (caller treats `dict.get(id, 0)`).
        """
        if not agent_ids:
            return {}
        chan = channel or 'voice'
        self.env.cr.execute("""
            SELECT agent_id, COUNT(*) AS load
              FROM connect_task_reservation
             WHERE agent_id = ANY(%s)
               AND channel = %s
               AND state IN ('offered', 'accepted')
          GROUP BY agent_id
        """, [list(agent_ids), chan])
        return {row[0]: row[1] for row in self.env.cr.fetchall()}

    # ------------------------------------------------------------------
    # Tiebreak ordering
    # ------------------------------------------------------------------

    @api.model
    def _ring_all_applies(self, task):
        """True when this task should fan out parallel offers to every
        eligible agent at once (ring_all). Voice push only — bridge tasks
        dial a specific re-entry path, and non-voice channels (chat / sms /
        email) have no "ring everyone" semantics.
        """
        queue = task.queue_id
        return bool(
            queue and queue.strategy == 'ring_all'
            and not task.is_bridge
            and (task.task_channel or 'voice') == 'voice')

    @api.model
    def _rank_candidates(self, candidates, task):
        """Order candidates by queue strategy.

        Returns a list (NOT a recordset), ordered by chosen criterion.
        For ring_all (voice push) the whole ordered list is offered in
        parallel by ``dispatch_task``; other strategies offer one agent at
        a time and ``dispatch_task`` takes ``ranked[0]``.
        """
        if not candidates:
            return []
        queue = task.queue_id
        strategy = queue.strategy if queue else 'longest_idle'

        if strategy == 'ring_all':
            if self._ring_all_applies(task):
                # Fan out to everyone; order by longest_idle for a stable,
                # fair offer sequence (all are offered regardless).
                agent_list = list(candidates)
                agent_list.sort(
                    key=lambda a: (a.activity_changed_at is None,
                                   a.activity_changed_at
                                   or fields.Datetime.now()))
                return agent_list
            # Bridge / non-voice can't fan out — fall back to single-best.
            strategy = 'longest_idle'

        agent_list = list(candidates)
        if strategy == 'longest_idle':
            # Sort by activity_changed_at ASC (oldest = longest idle).
            # Agents with no activity_changed_at sort last (newly logged in).
            def _key(a):
                t = a.activity_changed_at
                return (t is None, t or fields.Datetime.now(),
                        random.random())
            agent_list.sort(key=_key)
            return agent_list

        if strategy == 'round_robin':
            agent_list.sort(key=lambda a: a.id)
            if not agent_list:
                return []
            idx = (queue.last_agent_index + 1) % len(agent_list)
            chosen = agent_list[idx]
            # Do NOT advance the cursor here. _offer_reservation writes
            # last_agent_index ONLY after a successful claim — a
            # lock-denied or capacity-rejected candidate must not "burn"
            # its turn in the rotation.
            return [chosen]

        if strategy == 'weighted' or strategy == 'least_recently_offered':
            # Boost preferred via agent_queue_ids.is_preferred, then by
            # weight desc, then by activity_changed_at asc.
            queue_id = queue.id if queue else False
            assignment_by_agent = {}
            if queue_id:
                aqs = self.env['connect.agent.queue'].search([
                    ('queue_id', '=', queue_id),
                    ('agent_id', 'in', candidates.ids),
                ])
                for aq in aqs:
                    assignment_by_agent[aq.agent_id.id] = aq

            def _key(a):
                aq = assignment_by_agent.get(a.id)
                preferred = aq.is_preferred if aq else False
                weight = -((aq.weight if aq else 10))
                t = a.activity_changed_at
                return (
                    not preferred,
                    weight,
                    t is None,
                    t or fields.Datetime.now(),
                    random.random(),
                )
            agent_list.sort(key=_key)
            return agent_list

        # Fallback / unknown: longest_idle.
        agent_list.sort(
            key=lambda a: (a.activity_changed_at is None,
                           a.activity_changed_at or fields.Datetime.now()))
        return agent_list

    # ------------------------------------------------------------------
    # Dial — bridge vs standard
    # ------------------------------------------------------------------

    @api.model
    def _get_provider(self, provider_key):
        """Resolve the registered work provider for ``provider_key``.

        Returns the handler/provider model recordset on success, ``False``
        on failure. The handlers are AbstractModel services, so a resolved
        handler is an *empty* recordset and therefore FALSY. Callers MUST
        discriminate by identity (``is False`` / ``is not False``) — a plain
        ``if handler:`` / ``if not handler:`` truthiness test is ALWAYS wrong
        and silently routes every channel down the no-handler path.
        """
        if not provider_key:
            return False
        model_names = [
            f'connect.work.provider.{provider_key}',
            f'connect.channel.handler.{provider_key}',
        ]
        last_key_error = None
        try:
            for model_name in model_names:
                try:
                    return self.env[model_name]
                except KeyError as exc:
                    last_key_error = exc
                    continue
            if last_key_error:
                raise last_key_error
            return False
        except KeyError:
            _logger.error(
                '[dispatcher] event=channel_error channel=%s '
                'reason=no_handler', provider_key)
            return False
        except Exception:
            _logger.exception(
                '[dispatcher] event=channel_error channel=%s '
                'reason=handler_resolution_failed', provider_key)
            return False

    @api.model
    def _get_handler(self, channel):
        """Backward-compatible alias for provider resolution."""
        return self._get_provider(channel)

    @api.model
    def _serialize_work_item(self, reservation):
        reservation.ensure_one()
        provider = self._get_provider(
            reservation.task_id.task_channel or 'voice')
        if provider is False:
            return {
                'reservation_id': reservation.id,
                'task_id': reservation.task_id.id,
                'channel': reservation.task_id.task_channel,
                'state': reservation.state,
                'outcome': reservation.outcome,
                'title': 'Task #%s' % reservation.task_id.id,
                'subtitle': '',
                'actions': [],
            }
        return provider.serialize_work_item(reservation)

    @api.model
    def _dial_agent_for_reservation(self, res):
        """Route via the per-channel handler.

        Voice path: handler resolution returns
        `connect.channel.handler.voice` whose `offer()` delegates to
        `_dial_agent_for_bridge` / `_dial_agent_standard` unchanged.

        Channel isolation invariant: handler.offer is wrapped in
        try/except so a chat / sms / email handler raise does NOT
        cascade into the voice dispatch path. Failures are logged with
        `event=channel_error` and the reservation is closed `failed`.
        """
        channel = res.task_id.task_channel or 'voice'
        handler = self._get_handler(channel)
        if handler is False:
            # Genuinely unresolvable channel (misconfiguration), not a
            # transient miss — transient failures fall through to
            # handler.offer's except below and are recovered by the
            # reservation-timeout reconciler (-> timed_out -> redispatch).
            # Fail the task terminally FIRST so the subsequent _close does
            # not redispatch onto the same dead channel (which would recurse
            # no_handler -> redispatch -> no_handler ...). 'failed' is a
            # valid reservation outcome (mirrors connect.task.state.failed).
            _logger.error(
                '[dispatcher] event=channel_error channel=%s task_id=%s '
                'reason=no_handler', channel, res.task_id.id)
            try:
                res.task_id.write({'state': 'failed'})
                res._close('failed')
            except Exception:
                _logger.exception(
                    '[dispatcher] event=channel_error channel=%s '
                    'task_id=%s reason=close_failed', channel,
                    res.task_id.id)
            return False
        try:
            return handler.offer(res)
        except Exception:
            # Channel isolation: do not cascade. Log + return False;
            # reservation reconciler will redispatch the task.
            _logger.exception(
                '[dispatcher] event=channel_error channel=%s task_id=%s '
                'reservation_id=%s reason=handler_offer_raised',
                channel, res.task_id.id, res.id)
            return False

    @api.model
    def _dial_agent_standard(self, res):
        """Standard non-bridge dial. Creates a Twilio call to the agent's
        enabled channels (sip / client) and links the resulting CallSid to
        the reservation via agent_call_sid.

        On answer, channel.on_call_status looks up the reservation by
        (agent_id, agent_call_sid) and calls _accept().

        The agent leg renders TwiML that joins a per-task Conference room
        (NOT <Dial><Queue>), making the supervisor Conference Participant
        API reachable for ALL accepted tasks, not just bridge mode.
        Conference SID is captured on the first conference status webhook
        into ``task.conference_sid``.

        If ``task.queue_id.whisper_audio_id`` is configured, the agent
        leg starts with ``<Play>{whisper_url}</Play>`` BEFORE the
        ``<Dial><Conference>`` block. Tokens supported by the dynamic-audio
        substitution layer: ``{queue_name}``, ``{caller_name}``,
        ``{caller_number_spoken}``, ``{priority}``.
        """
        task = res.task_id
        agent = res.agent_id
        connect_user = agent.connect_user_id
        if not connect_user:
            _logger.warning(
                '[dispatcher] event=dial_skip reservation_id=%s '
                'reason=no_connect_user', res.id)
            return False

        try:
            client = self.env['connect.settings'].get_client()
        except Exception:
            _logger.exception(
                '[dispatcher] event=client_unavailable reservation_id=%s',
                res.id)
            return False

        api_url = self.env['connect.settings'].sudo().get_param('api_url') or ''
        record_status_url = urljoin(api_url, 'twilio/webhook/recordingstatus')
        status_url = urljoin(api_url, 'twilio/webhook/callstatus')
        conf_status_url = urljoin(
            api_url, 'twilio/webhook/queue/task_conference_status')

        queue = task.queue_id

        # Stable conference room name. For the standard inbound voice path
        # this was already established at caller-entry (queue.render →
        # task._ensure_conference_name) so the caller is ALREADY holding in
        # this exact room; the agent leg must REUSE it, never mint a fresh
        # one. _ensure_conference_name is idempotent and also covers the
        # bridge / direct-dial paths where the caller entered another way.
        conference_name = task._ensure_conference_name()

        # Whisper TwiML — rendered against the task record so dynamic
        # tokens ({queue_name}, {caller_number_spoken}, {priority}) resolve.
        # Skip emit when whisper_audio_id is NULL (do NOT emit empty).
        whisper_xml = self._render_whisper_xml(task)

        record_args = (
            f' record="record-from-answer" '
            f'recordingStatusCallback="{record_status_url}"'
            if queue.record_calls else '')

        # Conference flags:
        #   agent leg: endConferenceOnExit=true, muted=false, beep=false
        #   caller leg: endConferenceOnExit=false (handled in caller TwiML)
        twiml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Response>'
            f'{whisper_xml}'
            f'<Dial timeout="60"{record_args}>'
            f'<Conference startConferenceOnEnter="true" '
            f'endConferenceOnExit="true" muted="false" beep="false" '
            f'statusCallback="{conf_status_url}" '
            f'statusCallbackEvent="start end join leave" '
            f'statusCallbackMethod="POST">{conference_name}</Conference>'
            '</Dial>'
            '<Redirect/>'
            '</Response>'
        )

        # Caller ID — fallback chain: caller_number, queue default, system default.
        caller_id = task.caller_number
        if not caller_id:
            default_callerid = self.env['connect.twilio.outgoing_callerid'].search(
                [('is_default', '=', True)], limit=1)
            caller_id = default_callerid.number or False
        if not caller_id:
            _logger.warning(
                '[dispatcher] event=dial_skip reservation_id=%s '
                'reason=no_caller_id', res.id)
            return False

        enabled_channels = []
        if connect_user.sip_enabled:
            enabled_channels.append('sip')
        if connect_user.client_enabled:
            enabled_channels.append('client')

        first_sid = None
        for channel_type in enabled_channels:
            to = f'{channel_type}:{connect_user.uri}'
            try:
                call = client.calls.create(
                    twiml=twiml,
                    to=to,
                    from_=caller_id,
                    status_callback=status_url,
                    status_callback_event=[
                        'initiated', 'answered', 'completed'],
                    status_callback_method='POST',
                )
                if not first_sid:
                    first_sid = call.sid
                # Link EVERY leg to the reservation and stamp the agent so
                # channel.on_call_status / the conference winner-kick / the
                # leg-cancel path can resolve (reservation, agent) from any
                # leg — not just the first SID. Without this linkage the
                # answer/accept gates and the auto-ACW gate never fire and
                # ringing legs are never canceled.
                self.env['connect.channel'].sudo().create({
                    'sid': call.sid,
                    'parent_sid': task.caller_sid,
                    'called_pbx_user': connect_user.id,
                    'is_queue_agent_dial': True,
                    'queue_entry_id': task.id,
                    'reservation_id': res.id,
                })
            except Exception:
                _logger.exception(
                    '[dispatcher] event=dial_create_failed reservation_id=%s '
                    'channel=%s', res.id, channel_type)
        if first_sid:
            res.write({'agent_call_sid': first_sid})
        return bool(first_sid)

    @api.model
    def _dial_agent_for_bridge(self, res):
        """Conference-bridge dial — agent joins muted, etc.

        Bridge tasks flow through the standard dial path; the Conference
        is created at task-create time via task.conference_sid so the
        agent leg can join it directly.
        """
        return self._dial_agent_standard(res)

    # ------------------------------------------------------------------
    # Whisper TwiML rendering
    # ------------------------------------------------------------------

    @api.model
    def _render_whisper_xml(self, task):
        """Return ``<Play>...</Play>`` (or ``<Say>``) XML for the agent
        whisper, or ``''`` when the queue's ``whisper_audio_id`` is NULL.

        Tokens supported:
          {queue_name}            — task.queue_id.name
          {caller_name}           — task.caller_partner_id.name (or 'unknown caller')
          {caller_number_spoken}  — digit-by-digit caller_number
          {priority}              — 'VIP' if effective_priority >= 100 else 'standard'

        The ``connect.audio`` template engine renders {field.path} against
        the passed record by default. We synthesize the four custom tokens
        as a temporary write on the task (in-memory dict substitution).
        Implementation: render via ``audio.render(record=task)`` which
        produces a ``connect.audio.utterance`` (cached MP3 URL) wrapped in
        ``<Play>``. When source=twilio_tts (live <Say>), we emit a manual
        ``<Say>`` directly to avoid a round-trip through VoiceResponse.
        """
        if not task or not task.queue_id or not task.queue_id.whisper_audio_id:
            return ''
        audio = task.queue_id.whisper_audio_id

        # Build the synthetic substitution context. The tokens documented
        # in queue.whisper_audio_id help text are not native task fields,
        # so we resolve them here.
        digits = ' '.join(list(task.caller_number or '')) if task.caller_number else 'unknown'
        priority = 'VIP' if (task.effective_priority or 0) >= 100 else 'standard'
        caller_name = (
            task.caller_partner_id.name if task.caller_partner_id
            else (task.caller_number or 'unknown caller'))
        ctx = {
            'queue_name': task.queue_id.name or '',
            'caller_name': caller_name,
            'caller_number_spoken': digits,
            'priority': priority,
        }

        try:
            # Best-effort: use the audio's static_text and render directly.
            # We avoid the full audio.render() pipeline here because the
            # whisper template uses bespoke tokens (not field paths) and we
            # don't want to mutate task data just to satisfy the template
            # engine.
            text = (audio.static_text or '').format(**ctx)
        except Exception:
            _logger.exception(
                '[whisper] event=whisper_render_failed task_id=%s '
                'audio_id=%s', task.id, audio.id)
            return ''

        if not text:
            return ''

        # Source check: pre-rendered file vs live TTS.
        try:
            url = audio.get_play_url(record=task) if (
                audio.source != 'twilio_tts') else None
        except Exception:
            url = None

        if url:
            return f'<Play>{url}</Play>'
        # Live <Say> fallback. Use the Twilio default voice — full pronunciation
        # processing happens on the cached path; for whisper a plain <Say> is fine.
        from xml.sax.saxutils import escape as _xml_escape
        return f'<Say>{_xml_escape(text)}</Say>'
