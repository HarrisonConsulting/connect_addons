# -*- coding: utf-8 -*-
"""connect.task.reservation — the dispatch contract.

The reservation is the explicit offer made to an agent. Lifecycle:
    offered -> accepted -> closed
       \\------> closed (timed_out / unreachable / declined / revoked)

Invariant I6 — single open offer per (agent, channel) — is enforced two
ways:
1. UniqueIndex on (agent_id, channel) WHERE state IN ('offered', 'accepted')
   so an agent with voice=1 + chat=3 capacity can hold one open voice offer
   and one open chat offer simultaneously. Uses plain btree (no btree_gist
   required; Odoo.sh compatible).
2. Advisory lock in dispatcher._offer_reservation acquires the same
   per-agent namespace as agent._apply_transition, so concurrent transitions
   and offers serialize before they hit the constraint.

Acceptance is the only path to Talking (invariant I7) — channel.py's
on_call_status looks up an offered reservation by (agent_id, agent_call_sid)
and calls _accept(); no direct _set_agent_activity bypass.
"""

import logging
from datetime import timedelta

from odoo import _, api, fields, models

from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

from .task import HOLDING

_logger = logging.getLogger(__name__)


class ConnectTaskReservation(models.Model):
    _name = 'connect.task.reservation'
    _description = 'Task Reservation'
    _order = 'offered_at desc'

    task_id = fields.Many2one(
        'connect.task', required=True, ondelete='cascade', index=True,
    )
    agent_id = fields.Many2one(
        'connect.agent', required=True, ondelete='restrict', index=True,
    )
    queue_id = fields.Many2one(
        related='task_id.queue_id', store=True, index=True,
    )
    # Denormalized channel for the per-(agent, channel) unique constraint.
    # Stored + indexed so the constraint key is a btree column and the
    # dispatcher's capacity check can scan by (agent_id, channel, state)
    # without a join.
    channel = fields.Selection(
        related='task_id.task_channel', store=True, index=True,
        help='Reservation channel (denormalized from task for the per-'
             '(agent, channel) EXCLUDE constraint).',
    )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    state = fields.Selection([
        ('offered', 'Offered'),
        ('accepted', 'Accepted'),
        ('closed', 'Closed'),
    ], default='offered', required=True, index=True)
    outcome = fields.Selection([
        ('completed', 'Completed'),
        ('abandoned', 'Abandoned'),
        ('timed_out', 'Timed Out'),
        ('unreachable', 'Unreachable'),
        ('declined', 'Declined'),
        ('revoked', 'Revoked'),
        ('failed', 'Failed'),
    ], index=True,
       help='Terminal subkind set when state transitions to closed. '
            '``timed_out`` means the offer sat with the agent until '
            'timeout_at elapsed. ``unreachable`` means the agent dial leg '
            'reached a terminal carrier status inside '
            'queue.unreachable_grace_seconds — the endpoint never rang, so '
            'this is an infrastructure failure, not an agent who did not '
            'answer.')

    offered_at = fields.Datetime(
        required=True, default=fields.Datetime.now, index=True,
    )
    accepted_at = fields.Datetime()
    closed_at = fields.Datetime(index=True)
    timeout_at = fields.Datetime(
        required=True, index=True,
        help='offered_at + queue.reservation_timeout_seconds. The dispatcher '
             'schedules a queue_job at this eta, and a reconciler cron sweeps '
             'past timeout+grace as a safety net.',
    )

    # ------------------------------------------------------------------
    # Telephony linkage
    # ------------------------------------------------------------------
    agent_call_sid = fields.Char(
        index=True,
        help='carrier call reference for the agent leg. Populated by the dispatcher '
             'after the dial; channel.on_call_status uses this to find the '
             'reservation when a call is answered.',
    )
    attempt_id = fields.Many2one(
        'connect.queue.attempt',
        help='Linked attempt record for backward-compat reporting.',
    )

    # ------------------------------------------------------------------
    # Reporting helpers
    # ------------------------------------------------------------------
    decline_reason = fields.Char()
    duration_offer_to_accept_sec = fields.Integer(
        compute='_compute_durations', store=True,
        aggregator='avg',
    )
    duration_accept_to_close_sec = fields.Integer(
        compute='_compute_durations', store=True,
        aggregator='avg',
    )

    _state_idx = models.Index('(state, agent_id, timeout_at)')
    _agent_outcome_idx = models.Index('(agent_id, outcome, closed_at)')
    # Hot-path index for the dispatcher's per-(agent, channel) capacity
    # check (`_has_capacity`). Without this, the search filters by
    # `task_id.task_channel` and forces a join.
    _agent_channel_state_idx = models.Index(
        '(agent_id, channel, state)')

    # Single open offer per (agent, channel). Catches any race that
    # slipped through the dispatcher's advisory lock. Uses plain btree
    # (no btree_gist required; Odoo.sh-compatible).
    # Precedent: /mnt/odoo/19.0/odoo/addons/product/models/product_product.py:112
    _one_open_per_agent_channel = models.UniqueIndex(
        "(agent_id, channel) WHERE state IN ('offered', 'accepted')",
    )

    @api.depends('offered_at', 'accepted_at', 'closed_at')
    def _compute_durations(self):
        for rec in self:
            if rec.offered_at and rec.accepted_at:
                rec.duration_offer_to_accept_sec = int(
                    (rec.accepted_at - rec.offered_at).total_seconds())
            else:
                rec.duration_offer_to_accept_sec = 0
            if rec.accepted_at and rec.closed_at:
                rec.duration_accept_to_close_sec = int(
                    (rec.closed_at - rec.accepted_at).total_seconds())
            else:
                rec.duration_accept_to_close_sec = 0

    # ------------------------------------------------------------------
    # Lifecycle methods
    # ------------------------------------------------------------------

    def _accept(self):
        """Transition offered -> accepted; agent -> Talking; task -> assigned.

        First-accept-wins, and only while the caller holds. Under
        ``ring_all`` several reservations are open for one task (one per
        ringing agent); the FIRST to accept claims the task and the rest are
        revoked. The claim is a single atomic
        ``UPDATE ... WHERE state IN (holding states) RETURNING id`` — the
        row-level write lock serializes concurrent accepts for the same task
        across agents (the per-agent advisory lock cannot, since each agent
        locks a different key). A reservation that loses to another agent is
        a no-op (its agent is NOT pushed to Talking) and is later kicked from
        the conference. One whose task has ended is closed as revoked: the
        agent answered, so nothing counts against them.

        Idempotent: re-entry on a non-offered reservation is a no-op.
        Holds the task and per-agent advisory locks, in that order, so a
        concurrent timeout or overflow cannot close the offer under us.

        Returns True only for the winning accept.
        """
        self.ensure_one()
        from .agent import LOCK_NS, TASK_LOCK_NS
        self.env.cr.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            (TASK_LOCK_NS, self.task_id.id),
        )
        self.env.cr.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            (LOCK_NS, self.agent_id.id),
        )
        if self.state != 'offered':
            _logger.info(
                '[reservation] event=accept_noop reservation_id=%s state=%s',
                self.id, self.state)
            return False

        # Atomic task claim — first accept wins. The conditional UPDATE is
        # the cross-agent serialization point for ring_all: exactly one
        # reservation flips the task to 'assigned'. Flush any pending ORM
        # write to task.state first so the compare-and-set reads committed
        # intent (a still-buffered state='offered' would otherwise be flushed
        # AFTER our raw UPDATE and silently clobber the claim back).
        self.task_id.flush_recordset(['state'])
        self.env.cr.execute(
            "UPDATE connect_task SET state = 'assigned' "
            "WHERE id = %s AND state IN %s RETURNING id",
            (self.task_id.id, HOLDING),
        )
        if not self.env.cr.fetchone():
            _logger.info(
                '[reservation] event=accept_lost_race reservation_id=%s '
                'task_id=%s agent_id=%s',
                self.id, self.task_id.id, self.agent_id.id)
            if self.task_id.state != 'assigned':
                self._close('revoked')
            return False
        # The SQL write bypassed the ORM cache; drop the stale 'state' value.
        self.task_id.invalidate_recordset(['state'])

        now = fields.Datetime.now()
        latency_ms = int((now - self.offered_at).total_seconds() * 1000)
        self.write({'state': 'accepted', 'accepted_at': now})
        self.task_id.write({
            'assigned_at': now,
            'assigned_agent_id': self.agent_id.id,
            'last_agent_id': self.agent_id.id,
            'current_reservation_id': self.id,
        })
        # Land the task-row write as a clean, retryable 40001 (not laundered
        # into a 25P02 at the savepoint entry below); same rationale as _close.
        self.env.flush_all()
        talking = self.env.ref(
            'connect.activity_talking', raise_if_not_found=False)
        if talking:
            try:
                # Savepoint-isolate the best-effort transition. A bare except
                # logs the Python exception but does NOT un-poison an aborted
                # Postgres transaction — the next flush would then fail with
                # InFailedSqlTransaction and bury the real cause. The savepoint
                # rolls back to a clean point and re-raises the true error here.
                with self.env.cr.savepoint():
                    self.agent_id._apply_transition(
                        talking.id, source='dispatch')
            except Exception as exc:
                # An agent left Reserved is taken off the live call when that
                # state times out. The carrier is asked nothing before commit,
                # so the replayed accept repeats no request to it.
                reraise_if_concurrency_retry(exc)
                _logger.exception(
                    '[reservation] event=accept_transition_failed '
                    'reservation_id=%s agent_id=%s', self.id, self.agent_id.id)

        # Revoke every OTHER open reservation on this task (ring_all losers).
        # Closing as 'revoked' returns those agents to Ready, cancels their
        # ringing carrier legs, and is NOT counted toward auto-Not-Ready
        # (revoked != declined/timed_out). No-op for single-offer dispatch.
        siblings = self.search([
            ('task_id', '=', self.task_id.id),
            ('id', '!=', self.id),
            ('state', 'in', ('offered', 'accepted')),
        ])
        for sib in siblings:
            try:
                with self.env.cr.savepoint():
                    sib._close('revoked')
            except Exception as exc:
                reraise_if_concurrency_retry(exc)
                _logger.exception(
                    '[reservation] event=revoke_sibling_failed '
                    'reservation_id=%s winner_id=%s', sib.id, self.id)

        # Postcommit so listeners observe committed state only.
        self._emit_reservation_bus('accepted')
        _logger.info(
            '[reservation] event=res_accepted reservation_id=%s task_id=%s '
            'agent_id=%s latency_ms=%s siblings_revoked=%s',
            self.id, self.task_id.id, self.agent_id.id, latency_ms,
            len(siblings))
        return True

    def _cancel_dial_legs(self, except_sid=None):
        """End this reservation's outstanding agent-dial legs.

        A reservation may have several legs (sip + client). On accept we
        cancel the redundant endpoint(s) of the WINNER (``except_sid`` =
        the answered leg); on close we cancel ALL legs so a timed-out /
        revoked offer never leaves a phone ringing (defect: rapid re-offers
        used to stack live legs onto the same conference).

        No-op on legs already terminal; the carrier ends each live leg.
        """
        self.ensure_one()
        domain = [
            ('reservation_id', '=', self.id),
            ('is_queue_agent_dial', '=', True),
        ]
        if except_sid:
            domain.append(('sid', '!=', except_sid))
        channels = self.env['connect.channel'].sudo().search(domain)
        terminal = ('completed', 'busy', 'failed', 'no-answer', 'canceled')
        live = channels.filtered(
            lambda c: c.sid and (c.status or '') not in terminal)
        if not live:
            return
        try:
            self.env['connect.carrier']._carrier_call(
                'cancel_leg', self.task_id._carrier_provider(), self, live)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[reservation] event=cancel_legs_failed reservation_id=%s',
                self.id)

    def _close(self, outcome):
        """Close a reservation and trigger consequential transitions.

        Two mutually-exclusive consequence paths, keyed on the PRE-close
        state captured below:

        - prior_state == 'accepted' (the call had CONNECTED): the
          connected-call teardown runs (``_finalize_connected_call``) —
          finalize the task to 'completed' and wrap the agent Talking -> ACW.
          This converges the caller-hangup-first, agent-hangup-first,
          conference-finalize, and walk-off-mid-call paths on one wrap-up,
          regardless of the close ``outcome``.
        - prior_state == 'offered' + non-success outcome (timed_out /
          unreachable / declined / revoked of a never-answered offer): the
          agent transitions back to Ready (when still in a transitory state)
          and the task is re-dispatched. Auto-Not-Ready is checked for
          timed_out/unreachable/declined.

        Idempotent under concurrency: the per-agent advisory lock serializes
        two terminal status callbacks racing on the same reservation (one
        per dial leg). Without the lock both passed the ``state == 'closed'``
        read, both wrote, and the second raised
        ``could not serialize access due to concurrent update`` inside the
        agent transition. Acquiring the same lock _apply_transition uses
        makes the second caller block, then observe ``closed`` and no-op.

        Lock order (B-06): the TASK advisory lock is acquired before the
        per-agent lock, per the module ordering rule in models/agent.py.
        This method writes the shared connect_task row (pointer detach,
        redispatch state flip) and must not do so holding only the agent
        lock.
        """
        self.ensure_one()
        from .agent import LOCK_NS, TASK_LOCK_NS
        # Take TASK_LOCK_NS BEFORE LOCK_NS. Taking only the
        # agent lock and then writing connect_task below put this method in
        # a lock cycle against _abandon_while_holding, which writes the task
        # row (terminal state FIRST, under TASK_LOCK_NS) and then wants
        # LOCK_NS for each open reservation -> Postgres killed one side with
        # DeadlockDetected (production event=revoke_on_abandon_failed).
        # With the task lock first, a close racing an abandon blocks HERE
        # until the abandon commits, then reads the revoked/closed state and
        # no-ops. When _revoke_open_reservations calls us the transaction
        # already holds this exact lock; a same-transaction re-acquisition
        # is granted immediately, so there is no self-deadlock.
        # Guard on task_id for explicitness only -- it is required=True.
        if self.task_id:
            self.env.cr.execute(
                "SELECT pg_advisory_xact_lock(%s, %s)",
                (TASK_LOCK_NS, self.task_id.id),
            )
        if self.agent_id:
            self.env.cr.execute(
                "SELECT pg_advisory_xact_lock(%s, %s)",
                (LOCK_NS, self.agent_id.id),
            )
        self.invalidate_recordset(['state'])
        if self.state == 'closed':
            return False
        # Cancel outstanding carrier dial legs for any non-success close so a
        # timed-out / declined / revoked offer never leaves a phone ringing.
        # 'completed'/'abandoned' calls already happened — legs are terminal.
        if outcome not in ('completed', 'abandoned'):
            try:
                with self.env.cr.savepoint():
                    self._cancel_dial_legs()
            except Exception:
                _logger.exception(
                    '[reservation] event=cancel_legs_failed reservation_id=%s',
                    self.id)
        now = fields.Datetime.now()
        latency_ms = 0
        if self.offered_at:
            latency_ms = int((now - self.offered_at).total_seconds() * 1000)
        # Capture the pre-close state: 'accepted' means the call had
        # CONNECTED, which drives the connected-call teardown below
        # regardless of which leg ended it.
        prior_state = self.state
        self.write({
            'state': 'closed',
            'outcome': outcome,
            'closed_at': now,
        })
        # Detach current_reservation_id pointer on the task.
        if self.task_id.current_reservation_id == self:
            self.task_id.write({'current_reservation_id': False})

        # Flush the close write + task-pointer detach HERE, at a controlled
        # point, before any of the savepoint-wrapped consequence calls below.
        # Under concurrent ring_all timeouts, sibling reservations of the same
        # task close on DIFFERENT agents, so the per-agent advisory lock above
        # does NOT serialize them — their flushes race on the shared task row
        # and one gets a serialization failure (SQLSTATE 40001). That is a
        # RETRYABLE OperationalError that queue_job transparently retries.
        # If we instead let that flush first land at the entry of a downstream
        # ``with self.env.cr.savepoint():`` block, _FlushingSavepoint runs the
        # flush BEFORE issuing SAVEPOINT (odoo/sql_db.py), so the 40001 is
        # raised with no savepoint to roll back to; the surrounding
        # ``except Exception`` swallows it and leaves the transaction aborted.
        # The next innocent read (e.g. _maybe_auto_not_ready) then re-raises it
        # as a NON-retryable InFailedSqlTransaction (25P02), which queue_job
        # cannot retry and marks the job failed. Flushing here keeps the
        # conflict a clean, retryable 40001 on queue_job's auto-retry path.
        self.env.flush_all()

        # Connected-call teardown. When the reservation had connected
        # (prior_state == 'accepted') the call is over no matter which leg
        # ended it — caller-hangup-first ('completed' via channel.py),
        # agent-hangup-first ('completed'/'abandoned' via the agent leg),
        # the conference-status finalize signal, or an agent who walked off
        # mid-call ('revoked' from _apply_transition) all converge here.
        # Idempotently (a) finalize the task and (b) wrap the agent up. The
        # non-success OFFERED closes (timed_out/declined/revoked of a
        # never-answered offer) have prior_state == 'offered', so they keep
        # their existing back-to-Ready + re-dispatch path untouched.
        if prior_state == 'accepted':
            self._finalize_connected_call(now)
        elif outcome in ('timed_out', 'unreachable', 'declined', 'revoked'):
            # 'unreachable' MUST be in this set. It is the same
            # never-answered-offer shape as 'timed_out' (the split is only
            # about WHY the leg died), so it needs the identical
            # back-to-Ready + re-dispatch consequences. Omitting it would
            # leave the agent stuck in the transitory Reserved state and the
            # task stuck 'offered' with no reservation — a strictly worse
            # failure than the redial storm this split exists to stop.
            self._bump_task_unreachable_run(outcome)
            # Bring the agent back to Ready when still in a transitory
            # state. Manual Not-Ready transitions on the agent's part
            # while the offer was open are respected (category != transitory).
            if (self.agent_id and self.agent_id.activity_id
                    and self.agent_id.activity_id.category == 'transitory'):
                ready = self.env.ref(
                    'connect.activity_ready',
                    raise_if_not_found=False)
                if ready:
                    try:
                        with self.env.cr.savepoint():
                            self.agent_id._apply_transition(
                                ready.id, source='dispatch')
                    except Exception as exc:
                        reraise_if_concurrency_retry(exc)
                        _logger.exception(
                            '[reservation] event=close_transition_failed '
                            'reservation_id=%s agent_id=%s',
                            self.id, self.agent_id.id)
            if outcome in ('timed_out', 'unreachable', 'declined'):
                self._maybe_auto_not_ready()
            # Re-dispatch the task — but NOT while other reservations are
            # still open for it. Under ring_all the task holds one offer per
            # ringing agent; one agent timing out or declining must not bump
            # the task back to pending and re-fan while its peers are still
            # ringing (that produced re-offers mid-call). Only the LAST open
            # reservation closing triggers the redispatch.
            task = self.task_id
            others_open = self.search_count([
                ('task_id', '=', task.id),
                ('id', '!=', self.id),
                ('state', 'in', ('offered', 'accepted')),
            ])
            if not others_open:
                if task.state == 'offered':
                    task.write({'state': 'pending'})
                    # Same controlled-flush rationale as above: land this
                    # shared-task-row write as a clean, retryable 40001 now,
                    # not laundered into a 25P02 at the savepoint entry below.
                    self.env.flush_all()
                if task.state == 'pending':
                    try:
                        with self.env.cr.savepoint():
                            self.env['connect.dispatcher'].dispatch_task(task)
                    except Exception as exc:
                        # Don't strand a pending task on a transient conflict —
                        # let queue_job retry the whole close+redispatch.
                        reraise_if_concurrency_retry(exc)
                        _logger.exception(
                            '[dispatcher] event=redispatch_error task_id=%s',
                            task.id)
        self._emit_reservation_bus('closed')
        _logger.info(
            '[reservation] event=res_closed reservation_id=%s task_id=%s '
            'agent_id=%s outcome=%s latency_ms=%s',
            self.id, self.task_id.id,
            self.agent_id.id if self.agent_id else None,
            outcome, latency_ms)
        return True

    def _finalize_connected_call(self, now):
        """Idempotent connected-call teardown, shared by every leg-end path.

        Called from ``_close`` once the reservation has connected
        (prior_state == 'accepted'). Two consequences:

          1. Finalize the task to 'completed' (+ ended_at). Without this the
             per-conference voice task stayed 'assigned' forever — the
             reservation state was written but task.state never was. Guarded
             on ``state in ('assigned', 'offered')`` so it is a clean no-op
             when something already drove the task terminal (the chat/email
             ``work_provider.close`` path, or a double-fired carrier callback).
          2. Wrap the agent up Talking -> ACW, but ONLY when the agent is
             still specifically in Talking. If they already moved to ACW
             (agent-hangup path drove it) or to Ready/Not-Ready (walked off
             mid-call), this is a no-op. This is what makes the
             caller-hangup-first and agent-hangup-first paths converge on the
             SAME wrap-up. Non-voice agents (chat/email) are never in Talking,
             so they are never force-wrapped here.
        """
        self.ensure_one()
        # 1. Finalize the task (idempotent vs. the chat/email completion path
        #    and double-fired callbacks).
        if self.task_id and self.task_id.state in ('assigned', 'offered'):
            self.task_id.write({'state': 'completed', 'ended_at': now})
            # Flush the task-row write here so a serialization conflict on it
            # propagates as a clean, retryable 40001 instead of being laundered
            # into a 25P02 at the savepoint entry below.
            self.env.flush_all()
        # 2. Wrap the agent up — Talking-only, savepoint-isolated (mirrors the
        #    _accept ACW idiom so an aborted transition cannot poison the
        #    transaction).
        if not self.agent_id:
            return
        talking = self.env.ref(
            'connect.activity_talking', raise_if_not_found=False)
        acw = self.env.ref(
            'connect.activity_acw', raise_if_not_found=False)
        if not (talking and acw) or self.agent_id.activity_id != talking:
            return
        try:
            with self.env.cr.savepoint():
                self.agent_id._apply_transition(
                    acw.id, source='dispatch', allow_no_reason=True)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[reservation] event=connected_teardown_acw_failed '
                'reservation_id=%s agent_id=%s', self.id, self.agent_id.id)

    def _emit_reservation_bus(self, kind):
        """Emit reservation lifecycle event on the agent's bus channel.

        Postcommit so listeners only see committed state. Reuses the
        activity_changed channel pattern so a single subscriber can
        observe both surfaces.
        """
        if not self.agent_id:
            return
        agent_id = self.agent_id.id
        payload = {
            'reservation_id': self.id,
            'task_id': self.task_id.id if self.task_id else None,
            'agent_id': agent_id,
            'state': self.state,
            'outcome': self.outcome,
            'kind': kind,
        }
        try:
            with self.env.cr.savepoint():
                payload.update(
                    self.env['connect.dispatcher']._serialize_work_item(self))
        except Exception:
            _logger.exception(
                '[reservation] event=serialize_work_item_failed '
                'reservation_id=%s', self.id)
        env = self.env
        bus_channel = f"connect_agent_{agent_id}"

        def _emit():
            try:
                env['bus.bus']._sendone(
                    bus_channel, 'reservation_changed', payload)
            except Exception:
                _logger.exception(
                    '[reservation] event=bus_emit_failed reservation_id=%s '
                    'agent_id=%s', payload['reservation_id'], agent_id)
        try:
            self.env.cr.postcommit.add(_emit)
        except Exception:
            _logger.exception(
                '[reservation] event=postcommit_register_failed '
                'reservation_id=%s', self.id)

    def _dial_agent_async(self):
        """queue_job entry point for the deferred carrier dial.

        The reservation row + agent Reserved transition were committed by
        the inline path; this job places the actual HTTP call to the carrier
        without holding the webhook response open.
        """
        self.ensure_one()
        if self.state != 'offered':
            _logger.info(
                '[reservation] event=dial_skip_async reservation_id=%s '
                'state=%s', self.id, self.state)
            return False
        self.env['connect.dispatcher']._dial_agent_for_reservation(self)
        return True

    def _maybe_timeout(self):
        """queue_job entry point — called via with_delay(eta=timeout_at).

        Idempotent guard: only fires when the reservation is still
        `offered`. The reconciler cron is the at-least-once safety net
        for the case where the runner is down.

        The job runs with the rights it was queued with, which may be those of
        the webhook user, so the queue closes the offer as the system.
        """
        self.ensure_one()
        self = self.sudo()
        if self.state != 'offered':
            return False
        # If timeout is in the future (clock skew or rescheduling), bail.
        if self.timeout_at and self.timeout_at > fields.Datetime.now():
            return False
        return self._close('timed_out')

    def _bump_task_unreachable_run(self, outcome):
        """Maintain ``task.unreachable_attempts``, the consecutive run of
        offers whose agent leg died inside the grace window, and
        ``task.unreachable_since``, the timestamp of the run's start.

        The counter is what stops a task being held forever once the
        per-agent cooldown (B-04) has emptied its candidate set: at
        ``queue.max_unreachable_attempts`` the hunt is declared exhausted
        and the queue's overflow treatment runs, instead of the caller
        waiting out ``max_wait_time``.

        Reset on any other never-answered close: a 'declined' or a real
        'timed_out' proves the endpoint DID ring, so reachability is no
        longer in question. 'revoked' is a system-side cancel and says
        nothing either way, so it is left alone.
        """
        self.ensure_one()
        task = self.task_id
        if not task:
            return
        if outcome == 'unreachable':
            vals = {'unreachable_attempts': task.unreachable_attempts + 1}
            # unreachable_since marks the START of the run; it moves only
            # when a run begins, never on subsequent increments. It feeds
            # the queue.max_unreachable_hold_seconds time cap in
            # _hunt_exhausted_reason — the attempt cap alone is paced by
            # cooldown + sweep and can outlast the caller.
            if not task.unreachable_since:
                vals['unreachable_since'] = fields.Datetime.now()
            task.sudo().write(vals)
        elif outcome in ('timed_out', 'declined') and (
                task.unreachable_attempts or task.unreachable_since):
            task.sudo().write({
                'unreachable_attempts': 0,
                'unreachable_since': False,
            })
        else:
            return
        # Same controlled-flush rationale as the block above _close's own
        # flush_all(): this is a write to the SHARED task row, and the very
        # next statement in the caller enters a savepoint. _FlushingSavepoint
        # flushes BEFORE it issues SAVEPOINT (odoo/sql_db.py), so leaving
        # this dirty would have the conflict surface at the savepoint entry
        # with nothing to roll back to — the surrounding `except Exception`
        # swallows it and the transaction is left aborted for the next read
        # to re-raise as a non-retryable 25P02. Flushing here keeps it a
        # clean, retryable 40001 on the framework's retry path.
        self.env.flush_all()

    def _maybe_auto_not_ready(self):
        """Auto-Not-Ready policy: N consecutive timeouts/declines/unreachable
        legs on the agent triggers a transition to Not-Ready with the seeded
        reason.

        ``unreachable`` counts toward the streak deliberately. An endpoint
        that terminates the dial in under a second is not registered, and
        leaving that agent in the assignable pool is what let the dispatcher
        re-offer them once per second (F-02/F-05). Taking them Not-Ready is
        the durable form of the per-offer cooldown; the agent recovers it by
        going Ready again from the softphone.

        Threshold is per-queue (auto_not_ready_consecutive_declines).
        Scans recent reservations DESC by closed_at within the last hour.
        Any non-decline/timeout outcome breaks the streak.
        """
        self.ensure_one()
        queue = self.task_id.queue_id
        threshold = (queue.auto_not_ready_consecutive_declines
                     if queue else 0) or 0
        if threshold <= 0:
            return False
        cutoff = fields.Datetime.now() - timedelta(hours=1)
        recent = self.env['connect.task.reservation'].search([
            ('agent_id', '=', self.agent_id.id),
            ('state', '=', 'closed'),
            ('closed_at', '>=', cutoff),
        ], order='closed_at desc', limit=threshold * 2)
        streak = 0
        broken = False
        for r in recent:
            if r.outcome in ('timed_out', 'unreachable', 'declined'):
                streak += 1
                if streak >= threshold:
                    break
            else:
                # Any other outcome (completed/abandoned/revoked) breaks
                # the streak — agent had a successful or non-fault close.
                broken = True
                break
        if broken or streak < threshold:
            return False
        not_ready = self.env.ref(
            'connect.activity_not_ready', raise_if_not_found=False)
        reason = self.env.ref(
            'connect.reason_not_ready_consecutive_declines',
            raise_if_not_found=False)
        if not not_ready:
            return False
        try:
            with self.env.cr.savepoint():
                self.agent_id._apply_transition(
                    not_ready.id, reason=reason, source='system',
                    allow_no_reason=True)
            _logger.warning(
                '[reservation] event=auto_not_ready agent_id=%s threshold=%s',
                self.agent_id.id, threshold)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[reservation] event=auto_not_ready_failed agent_id=%s',
                self.agent_id.id)
        return True

    @api.model
    def _cron_reconcile_offered_reservations(self):
        """At-least-once safety net for reservation timeouts.

        Sweeps offered reservations past timeout_at + grace and closes
        them as timed_out.
        """
        grace = int(self.env['ir.config_parameter'].sudo().get_param(
            'connect.queue.reservation_reconciler_grace_sec', '15'))
        cutoff = fields.Datetime.now() - timedelta(seconds=grace)
        # Bounded. This sweep runs every 60s and is the safety net for the
        # reservation timeout, so it has to stay cheap under exactly the
        # conditions that produce a backlog. An unbounded search here loaded
        # every stale reservation and closed them one savepoint at a time,
        # which is fine at three rows and pathological at three thousand.
        # The cap is logged rather than silent: a run that hits it means a
        # backlog is building and the next tick will take the next slice.
        batch = int(self.env['ir.config_parameter'].sudo().get_param(
            'connect.queue.reservation_reconciler_batch', '500'))
        stale = self.search([
            ('state', '=', 'offered'),
            ('timeout_at', '<', cutoff),
        ], order='timeout_at, id', limit=batch)
        if len(stale) == batch:
            _logger.warning(
                '[reservation] event=reconcile_batch_capped limit=%s '
                'reason=more_stale_reservations_remain', batch)
        closed_count = 0
        for res in stale:
            try:
                # Per-row savepoint so one poisoned close can't abort the
                # whole sweep transaction. Count only after a clean release.
                with self.env.cr.savepoint():
                    closed = res._close('timed_out')
                if closed:
                    closed_count += 1
            except Exception:
                _logger.exception(
                    '[reservation] event=reconcile_failed reservation_id=%s',
                    res.id)
        if closed_count:
            _logger.info(
                '[reservation] event=reconcile_swept count=%s',
                closed_count)
        return closed_count
