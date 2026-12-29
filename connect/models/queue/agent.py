# -*- coding: utf-8 -*-
"""connect.agent — agent identity, state machine, advisory-locked transitions.

The agent state machine sits on top of `connect.user` via plain Many2one
composition (not delegation/inheritance). Every transition runs under a
per-agent transaction-scoped advisory lock.

With the queue engine, `presence_status` / `dnd_enabled` on
connect.user are non-stored computes derived from agent activity (see
models/connect_user.py). Community installs retain the stored fields.
"""

import logging
from datetime import timedelta

import psycopg2

from odoo import Command, _, api, fields, models
from odoo.api import Environment
from odoo.exceptions import UserError, ValidationError
from odoo.modules.registry import Registry

from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

_logger = logging.getLogger(__name__)

# Module-scoped advisory-lock namespace for the two-argument
# pg_advisory_xact_lock(ns, key). ASCII 'CENQ' = Connect enqueue.
LOCK_NS = 0x43454E51  # 1128354129 / b'CENQ'

# Distinct advisory-lock namespace for TASK-id locks. Because LOCK_NS keys on
# agent.id, a task-id lock taken in LOCK_NS could collide with an agent-id lock
# whenever task.id == agent.id (both are int4 PKs). A separate namespace keeps
# the (namespace, key) spaces disjoint so a task lock never blocks/aliases an
# agent lock. ASCII 'TSKL' = task lock; stays under int4 max (2147483647).
TASK_LOCK_NS = 0x54534B4C  # 1414746956 / b'TSKL'

# LOCK-ORDERING RULE (B-06 / F-04). One global acquisition order, everywhere:
#
#   1. TASK_LOCK_NS (task.id)   -- always BEFORE any LOCK_NS key
#   2. LOCK_NS (agent.id)       -- multiple keys in ascending agent_id order
#   3. row locks                -- no connect_task row is written before the
#                                  advisory locks that path will need are held
#
# Why: the two namespaces cannot deadlock against each other (disjoint key
# spaces), but an advisory lock CAN deadlock against a ROW lock. Production
# 40P01s (event=revoke_on_abandon_failed) came from exactly that:
# task._abandon_while_holding held the connect_task row (terminal-state-FIRST
# write under TASK_LOCK_NS) and wanted LOCK_NS per open reservation, while
# task_reservation._close held LOCK_NS and wanted the connect_task row.
# Any new code path that takes either namespace, or writes connect_task while
# holding one, MUST follow this order. Enforced by tests/test_lock_ordering.py.


class ConnectAgent(models.Model):
    _name = 'connect.agent'
    _description = 'Connect Agent'
    _rec_name = 'display_name'
    _order = 'display_name'

    # Category → (presence_status, dnd_enabled) projection. Single source
    # of truth for the mapping; consumed by models/connect_user.py.
    _PRESENCE_MAP = {
        'available':   ('available', False),
        'unavailable': ('available', True),
        'busy':        ('on_call',   False),
        'transitory':  ('on_call',   True),
        'offline':     ('offline',   False),
    }

    # Composition over delegation. Every other FK to connect.user in this
    # codebase uses ondelete='set null' or 'restrict' to preserve historical
    # call identity. _inherits would cascade-unlink the parent, not enforce
    # uniqueness of connect_user_id, and break copy() semantics.
    connect_user_id = fields.Many2one(
        'connect.user',
        string='Connect User',
        required=True,
        ondelete='restrict',
        index=True,
        help='The core PBX extension profile bound to this agent. Preserved on archiving to maintain historic call records.',
    )

    display_name = fields.Char(
        compute='_compute_display_name', store=True, index=True,
        help='Unified display tag formatted as "username (extension)" for directory and softphone searches.',
    )
    username = fields.Char(
        store=True, index=True,
        help='The unique PBX account username used for system-wide softphone registration.',
    )
    user_id = fields.Many2one(
        related='connect_user_id.user', store=True, index=True,
        help='The associated Odoo user record, enabling contextual notification routing and role-based permissions.',
    )

    # State machine
    activity_id = fields.Many2one(
        'connect.agent.activity', required=True, index=True,
        default=lambda self: self.env.ref(
            'connect.activity_offline', raise_if_not_found=False),
        help='The active state defining the agent\'s current work status (e.g., Available, Busy, Offline). Controlled via state transitions.',
    )
    current_log_id = fields.Many2one(
        'connect.agent.activity.log',
        help='The active state-tracking log entry, closed and finalized automatically upon agent status transitions.',
    )
    activity_changed_at = fields.Datetime(
        related='current_log_id.started_at', store=True,
        help='The exact timestamp representing when the agent entered their current work status.',
    )

    attributes = fields.Json(
        default=lambda self: {},
        help='JSON dictionary storing flexible metadata tags utilized by call routing scripts and dispatch algorithms.',
    )

    # Relations
    queue_ids = fields.One2many(
        'connect.agent.queue', 'agent_id', string='Queues',
        help='The list of queue pools this agent is assigned to for task and call dispatching.',
    )
    activity_log_ids = fields.One2many(
        'connect.agent.activity.log', 'agent_id',
        help='The complete historical record of agent status durations, utilized for pivot-based utilization metrics.',
    )
    skill_ids = fields.One2many(
        'connect.agent.skill', 'agent_id', string='Skills',
        help='The catalog of skill competencies and certification levels assigned to this agent for skill-based routing.',
    )
    channel_capacity_ids = fields.One2many(
        'connect.agent.channel.capacity', 'agent_id',
        string='Per-channel Capacity',
        help='The channel capability thresholds defining how many concurrent sessions (e.g., chat, email, voice) this agent can accept.',
    )

    auto_observe_meetings = fields.Boolean(
        string='Auto In-Meeting Status',
        default=False,
        help='When checked, automatically transitions the agent\'s status to "In Meeting" during scheduled Odoo Calendar slots (DND mode).',
    )

    # Ready-liveness. 'Ready' has no timeout_seconds and the
    # stuck-activity reconciler sweeps only busy/transitory categories, so
    # an agent whose browser session died while Ready stayed "Ready"
    # indefinitely (production: agents Ready continuously for 7 weeks),
    # absorbing offers and full ring-outs that nothing could ever answer.
    # The reconciler flips such agents Offline when NO liveness signal is
    # fresher than this threshold. Signals are READ-ONLY on this side (no
    # new write traffic on connect_user — see F-06):
    #   - mail.presence.last_poll: core websocket heartbeat, refreshed
    #     every ~60s while any tab of the agent's Odoo user is connected
    #     (UPDATE_PRESENCE_DELAY, /mnt/19/odoo/addons/mail/models/
    #     mail_presence.py:8; core precedent for deriving worker state
    #     from it: /mnt/19/odoo/addons/hr_presence).
    #   - connect_user.presence_updated: softphone-event heartbeat written
    #     by phone.js on Device register/call events.
    #   - activity_changed_at: the Ready transition itself, so a freshly
    #     Ready agent always gets a full threshold window.
    ready_liveness_timeout_seconds = fields.Integer(
        string='Ready Liveness Timeout (s)',
        default=900,
        help='Flip this agent from Ready to Offline when no liveness '
             'signal (Odoo websocket presence, softphone presence event, '
             'or the Ready transition itself) is fresher than this many '
             'seconds. 0 disables the check. Keep it well above 300s: the '
             'websocket heartbeat ticks about once a minute. Set 0 ONLY '
             'for a headless endpoint with no browser (e.g. a SIP/PBX '
             'bridge pseudo-agent) that an operator vouches for — such an '
             'endpoint can never look live here and is otherwise policed '
             'only by offer outcomes (unreachable cooldown and the '
             'auto-Not-Ready streak).',
    )

    # Multi-team supports cross-skilled agents (e.g. sales+billing). New
    # agents auto-default to the 'Unassigned' team via create() override.
    # tracking=True is omitted because connect.agent does not inherit
    # mail.thread — membership audit lives on connect.team.agent_ids via
    # connect.team's mail.thread chatter.
    team_ids = fields.Many2many(
        'connect.team',
        'connect_agent_team_rel', 'agent_id', 'team_id',
        string='Teams',
        help='Teams this agent belongs to. Multi-team supports cross-'
             'skilled agents (e.g. sales+billing). New agents auto-default '
             "to the 'Unassigned' team via create() override (Q2 in PRD).")

    _connect_user_uniq = models.Constraint(
        'UNIQUE(connect_user_id)',
        'An agent is already registered for this Connect user.',
    )

    @api.depends('connect_user_id.name', 'username')
    def _compute_display_name(self):
        for rec in self:
            rec.display_name = rec.username or rec.connect_user_id.name or ''

    def copy(self, default=None):
        # Each connect_user_id is unique; silent copy would collide on the
        # UNIQUE constraint. The business answer is "create a new connect.user,
        # then register a new agent against it."
        raise UserError(_(
            "Agents cannot be duplicated. Create a new Connect user and "
            "register a new agent against it."
        ))

    @api.model_create_multi
    def create(self, vals_list):
        """Seed each new agent with an open Offline activity log so
        current_log_id is never NULL. Without this, freshly-created agents
        would skip the close-old-log branch on first set_activity and the
        current_log_id pointer would only become populated on the second
        transition."""
        # Default new agents to the Unassigned team so team_ids is never
        # empty. An empty team_ids would silently mean "every supervisor
        # sees them" under the D7 fallback. Set on vals_list pre-create
        # so the DB row is born with the value, consistent with task
        # create's original_team_id snapshot pattern.
        unassigned = self.env.ref(
            'connect.team_unassigned', raise_if_not_found=False)
        if unassigned:
            for vals in vals_list:
                if 'team_ids' not in vals:
                    vals['team_ids'] = [Command.link(unassigned.id)]
        agents = super().create(vals_list)
        offline = self.env.ref(
            'connect.activity_offline', raise_if_not_found=False)
        if not offline:
            return agents
        now = fields.Datetime.now()
        Log = self.env['connect.agent.activity.log']
        for agent in agents:
            if agent.current_log_id:
                continue
            log = Log.create({
                'agent_id': agent.id,
                'activity_id': offline.id,
                'started_at': now,
                'source': 'system',
            })
            agent.write({
                'activity_id': offline.id,
                'current_log_id': log.id,
            })
        # Auto-seed a default voice capacity row so the `missing_capacity`
        # health invariant doesn't fire on every new agent created from
        # the admin UI.
        Capacity = self.env['connect.agent.channel.capacity']
        for agent in agents:
            if not agent.channel_capacity_ids.filtered(
                lambda c: c.channel == 'voice'):
                Capacity.create({
                    'agent_id': agent.id,
                    'channel': 'voice',
                    'max_concurrent': 1,
                })
        return agents

    # ------------------------------------------------------------------
    # State machine — advisory-locked, dual-writing, reconciler-safe
    # ------------------------------------------------------------------

    def _lock_for_transition(self):
        """Serialize concurrent state transitions for this agent.

        Transaction-scoped: releases at commit/rollback. Any second
        set_activity on the same agent in a concurrent transaction blocks
        here until we commit. The dispatcher's Reserved transition takes
        the same lock.
        """
        self.ensure_one()
        self.env.cr.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            (LOCK_NS, self.id),
        )

    def _lock_open_offers(self):
        """Lock the tasks of this agent's open offers, in ascending order.

        A transition that closes those offers takes these locks before the
        agent's, per the ordering rule above.
        """
        self.ensure_one()
        offers = self.env['connect.task.reservation'].search([
            ('agent_id', '=', self.id),
            ('state', 'in', ('offered', 'accepted')),
        ])
        for task_id in sorted(offers.task_id.ids):
            self.env.cr.execute(
                "SELECT pg_advisory_xact_lock(%s, %s)",
                (TASK_LOCK_NS, task_id),
            )

    def _apply_transition(self, activity_id, reason=None, source='manual',
                          allow_no_reason=False):
        """Atomic transition primitive shared by all entry points.

        Holds the advisory lock, validates the activity, validates the
        reason ownership when one is provided, closes the open log, opens
        a fresh log, dual-writes the legacy presence fields, schedules the
        timeout auto-transition, and emits the bus notification post-commit.

        Args:
            activity_id: int — id of target connect.agent.activity.
            reason: connect.agent.activity.reason recordset (optional).
            source: see connect.agent.activity.log.source enum.
            allow_no_reason: when True, requires_reason activities can be
                entered with reason=None. The channel-driven ACW path uses
                this — the operator is forced to pick a disposition before
                exiting wrap-up via the softphone widget, but the entry
                itself does not block on the reason.

        Returns the new connect.agent.activity.log record.
        """
        self.ensure_one()
        activity = self.env['connect.agent.activity'].browse(activity_id)
        if not activity.exists():
            raise ValidationError(_(
                "Activity %(aid)s does not exist.", aid=activity_id))
        if activity.requires_reason and not reason and not allow_no_reason:
            raise ValidationError(_(
                "Activity %(name)s requires a reason code.",
                name=activity.name,
            ))
        if reason and reason.activity_id != activity:
            raise ValidationError(_(
                "Reason %(rname)s does not belong to activity %(aname)s.",
                rname=reason.name, aname=activity.name,
            ))

        closes_offers = activity.category not in ('transitory', 'busy')
        if closes_offers:
            self._lock_open_offers()
        self._lock_for_transition()

        now = fields.Datetime.now()
        if self.current_log_id:
            duration = 0
            if self.current_log_id.started_at:
                duration = int(
                    (now - self.current_log_id.started_at).total_seconds())
            self.current_log_id.write({
                'ended_at': now,
                'duration_sec': duration,
            })
            self.current_log_id.flush_recordset(['ended_at'])  # hot-patch: flush close UPDATE before INSERT (one-open-per-agent index)
        new_log = self.env['connect.agent.activity.log'].create({
            'agent_id': self.id,
            'activity_id': activity_id,
            'started_at': now,
            'reason_id': reason.id if reason else False,
            'source': source,
        })
        self.write({
            'activity_id': activity_id,
            'current_log_id': new_log.id,
        })

        # presence_status / dnd_enabled on connect.user are non-stored computes
        # (models/connect_user.py) derived from activity_id.category.
        # _get_available_agents in queue.py reads can_be_assigned directly.
        if activity.category not in self._PRESENCE_MAP:
            _logger.warning(
                'Unknown activity category %r on activity %s; legacy '
                'presence projection will fall back to offline.',
                activity.category, activity.name)

        # Postcommit-defer the bus notification so listeners only see state
        # that has actually committed. Capture the channel + payload in the
        # closure so the lambda is environment-independent at fire time.
        agent_id = self.id
        bus_channel = f"connect_agent_{agent_id}"
        payload = {
            'agent_id': agent_id,
            'activity_id': activity_id,
            'activity_name': activity.name,
            'started_at': now.isoformat() + 'Z',
            'reason_id': reason.id if reason else None,
        }
        env = self.env

        def _emit_bus():
            try:
                env['bus.bus']._sendone(
                    bus_channel, 'activity_changed', payload)
            except Exception:
                _logger.exception(
                    'Bus notification failed for agent %s activity %s',
                    agent_id, activity_id)
        self.env.cr.postcommit.add(_emit_bus)

        # Agent activity transitions change the dashboard counts
        # (ready/busy/not_ready buckets). _apply_transition is the
        # canonical gateway for all transitions, so emitting here covers
        # them all. Deduped per-transaction inside _notify_dashboard_changed.
        self.env['connect.queue'].sudo()._notify_dashboard_changed()

        # Agent-pull dispatch on Ready transition. Fires AFTER the activity
        # write commits so the dispatcher sees a consistent state.
        #
        # It MUST run on a fresh cursor. cr.postcommit callbacks are invoked
        # from inside Cursor.commit(), immediately after the COMMIT — so any
        # DB work done on the SAME cursor opens a new transaction that this
        # commit() will never close, and Cursor._close() rolls it back. The
        # dispatch appeared to run (it even placed the carrier dial) while the
        # reservation INSERT and the task state write silently vanished, so
        # an agent going Ready never actually picked up the call that was
        # already waiting. Precedent for the fresh-cursor pattern:
        # /mnt/19/odoo/addons/bus/models/bus.py (postcommit NOTIFY) and
        # /mnt/19/odoo/addons/hr_presence/models/ir_websocket.py.
        #
        # The offer is the queue's own work, so it runs as the system: the
        # webhook user cannot read the activities, and an agent cannot write
        # a task. The user is kept, as the author of what is written.
        ready_ref = self.env.ref(
            'connect.activity_ready', raise_if_not_found=False)
        if ready_ref and activity_id == ready_ref.id:
            db_name = self.env.cr.dbname
            uid = self.env.uid

            def _dispatch_after_commit():
                try:
                    with Registry(db_name).cursor() as new_cr:
                        new_env = Environment(new_cr, uid, {}, su=True)
                        new_env['connect.dispatcher'].dispatch_for_agent(
                            new_env['connect.agent'].browse(agent_id))
                except Exception:
                    _logger.exception(
                        '[dispatcher] event=postcommit_dispatch_failed '
                        'agent_id=%s', agent_id)
            self.env.cr.postcommit.add(_dispatch_after_commit)

        # Schedule auto-transition if configured. queue_job's identity_key
        # contract: when a job with the same key is already PENDING, a new
        # enqueue is REJECTED (no-op), not used to replace the prior job.
        # The _maybe_auto_transition guard (current_log_id != log_id) is
        # what makes this correct: a stale prior job will fire later and
        # see a newer log_id, then no-op. The reconciler cron is the
        # at-least-once safety net for the case where the runner is down
        # and the eta'd job never fires.
        if activity.timeout_seconds and activity.next_activity_id:
            try:
                with_delay = getattr(self, 'with_delay', None)
                if with_delay:
                    with_delay(
                        channel='root.connect.dispatch.agent',
                        identity_key=(
                            f'connect.agent.{self.id}.autotx'),
                        eta=now + timedelta(
                            seconds=activity.timeout_seconds),
                    )._maybe_auto_transition(new_log.id)
            except Exception as exc:
                # The enqueue INSERTs into the queue_job table; a serialization
                # conflict there must propagate (the unprotected search below
                # would otherwise re-surface the poisoned txn as a 25P02).
                reraise_if_concurrency_retry(exc)
                _logger.exception(
                    'with_delay schedule failed for agent %s; reconciler '
                    'cron will rescue.', self.id)

        # When transitioning to a category that is NOT transitory/busy
        # (e.g. the agent walked away from a ringing offer or hung up
        # mid-call), close any open reservation on this agent so dispatch
        # can re-offer the task to the next-best agent without waiting for
        # the reservation reconciler. The _close('revoked') path detaches
        # current_reservation_id and re-dispatches the task.
        # Skip when transitioning INTO a transitory state (e.g. Reserved
        # or ACW) — those are part of the offer/accept flow and the
        # reservation must stay open across them.
        if closes_offers:
            open_reservations = self.env['connect.task.reservation'].search([
                ('agent_id', '=', self.id),
                ('state', 'in', ('offered', 'accepted')),
            ])
            for r in open_reservations:
                try:
                    r._close('revoked')
                except Exception as exc:
                    # Don't swallow a serialization conflict from _close — it
                    # would poison the txn and silently roll back this whole
                    # transition. Let the framework retry the unit instead.
                    reraise_if_concurrency_retry(exc)
                    _logger.exception(
                        '[reservation] event=revoke_on_transition_failed '
                        'reservation_id=%s agent_id=%s', r.id, self.id)

        return new_log

    def set_activity(self, activity_id, reason=None, source='manual'):
        """Public state-machine entry point for manual transitions.

        Delegates to _apply_transition with allow_no_reason=False so
        requires_reason activities (ACW, Consult, Not Ready) cannot be
        entered without a disposition. The channel-driven ACW path in
        models/channel.py calls _apply_transition directly with
        allow_no_reason=True.
        """
        return self._apply_transition(
            activity_id, reason=reason, source=source, allow_no_reason=False)

    def _maybe_auto_transition(self, log_id):
        """Guard: only fire if the log is still the current open one."""
        self.ensure_one()
        if not self.current_log_id or self.current_log_id.id != log_id:
            return  # Agent transitioned manually; no-op
        next_act = self.activity_id.next_activity_id
        if next_act:
            self._apply_transition(
                next_act.id, source='auto', allow_no_reason=True)

    def login(self, source='softphone'):
        """Transition Offline -> Ready. Idempotent: no-op when already non-Offline."""
        self.ensure_one()
        if not self.activity_id or self.activity_id.category != 'offline':
            return False
        ready = self.env.ref(
            'connect.activity_ready', raise_if_not_found=False)
        if not ready:
            return False
        return self._apply_transition(ready.id, source=source)

    def logout(self, source='softphone'):
        """Transition any -> Offline. Idempotent: no-op when already Offline."""
        self.ensure_one()
        if self.activity_id and self.activity_id.category == 'offline':
            return False
        offline = self.env.ref(
            'connect.activity_offline', raise_if_not_found=False)
        if not offline:
            return False
        return self._apply_transition(
            offline.id, source=source, allow_no_reason=True)

    def action_force_not_ready(self):
        """Supervisor break-glass: force agent into Not Ready.

        Any state reset must go through `_apply_transition` so the
        advisory lock holds, open reservations are revoked, and the
        activity_log row closes cleanly. Direct ORM writes to
        `activity_id` would bypass all three.

        Uses the seeded `reason_supervisor_forced` when available; falls
        back to `_apply_transition(allow_no_reason=True)` when the seed
        is missing.
        """
        self.ensure_one()
        not_ready = self.env.ref(
            'connect.activity_not_ready', raise_if_not_found=False)
        if not not_ready:
            return False
        reason = self.env.ref(
            'connect.reason_supervisor_forced',
            raise_if_not_found=False)
        return self._apply_transition(
            not_ready.id,
            reason=reason.id if reason else None,
            source='supervisor',
            allow_no_reason=not bool(reason))

    @api.model
    def _cron_reconcile_stuck_activities(self):
        """Rescue agents stuck in transitory/busy states past timeout.

        Runs every minute via ir.cron. queue_job identity_key dedups pending
        jobs only; if the runner is down, the eta'd job never fires and
        agents would sit in ACW forever. This sweep is the at-least-once
        safety net.

        Does not hold its own lock — _apply_transition()'s advisory lock
        serializes the reconciler against concurrent manual transitions.

        S1: when an ACW agent's current log has no reason_id (channel-driven
        entry where the operator never picked a disposition), stamp
        reason_acw_other before closing so the log is operationally
        observable as "Other" rather than NULL.
        """
        grace = int(self.env['ir.config_parameter'].sudo().get_param(
            'connect.queue.reconciler_grace_sec', '60'))
        now = fields.Datetime.now()
        # Defensive wrap on the candidate query: Odoo.sh recycles cron
        # workers periodically; if the recycle hits between starting and
        # the first DB read, psycopg2 raises InterfaceError("cursor
        # already closed"). Catching it here and bailing cleanly avoids
        # re-raising into ir_cron which itself can choke trying to record
        # the failure. The cron is idempotent — the next tick recovers.
        try:
            candidates = self.search([
                ('activity_id.timeout_seconds', '>', 0),
                ('activity_id.category', 'in', ('busy', 'transitory')),
                ('activity_id.next_activity_id', '!=', False),
                ('current_log_id.ended_at', '=', False),
            ])
        except psycopg2.InterfaceError:
            _logger.warning(
                '[reconciler] event=cron_cursor_closed '
                'detail=worker_recycle_race; next tick will retry')
            return
        except psycopg2.OperationalError as e:
            _logger.warning(
                '[reconciler] event=cron_db_unavailable '
                'detail=%s; next tick will retry', e)
            return
        fallback_acw_reason = self.env.ref(
            'connect.reason_acw_other', raise_if_not_found=False)
        for agent in candidates:
            log = agent.current_log_id
            if not log or not log.started_at:
                continue
            deadline = log.started_at + timedelta(
                seconds=agent.activity_id.timeout_seconds + grace)
            if now < deadline:
                continue
            try:
                # Per-agent savepoint: a serialization conflict on one agent
                # rolls back just this agent and the loop continues; the next
                # tick retries it. Without it, one conflict poisons the txn and
                # silently wipes the whole tick's reconciliation.
                with self.env.cr.savepoint():
                    # Backfill an "Other" disposition for reasonless ACW logs
                    # so the report surface never shows NULL reasons.
                    if (agent.activity_id.requires_reason
                            and not log.reason_id
                            and fallback_acw_reason
                            and fallback_acw_reason.activity_id == agent.activity_id):
                        log.write({'reason_id': fallback_acw_reason.id})
                    agent._apply_transition(
                        agent.activity_id.next_activity_id.id,
                        source='reconciler',
                        allow_no_reason=True,
                    )
            except Exception:
                _logger.exception(
                    'Reconciler failed for agent %s', agent.id)

        # Defense-in-depth: rescue agents stranded in 'Talking' (busy, no
        # timeout, so the timed-activity sweep above never sees them).
        self._reconcile_stuck_talking()

        # Flip assignable agents whose session shows no life signs
        # Offline, so a dead endpoint stops being an ACD candidate.
        self._reconcile_stale_ready()

    def _reconcile_stuck_talking(self):
        """Backstop for an agent stranded in 'Talking' with no open work.

        'Talking' has category=busy and NO timeout, so the primary reconciler
        cannot rescue it. The normal exit is reservation._close's
        connected-call teardown (Talking -> ACW); this is the safety net for a
        dropped carrier callstatus webhook that left the agent — and therefore
        the whole queue — wedged (Talking is can_be_assigned=False).

        Two guards protect a genuinely live call from being force-wrapped:

          - The agent must have NO open reservation (offered/accepted). A real
            queue call still holds an accepted reservation, so it is never
            touched. A DIRECT (non-queue) softphone call also parks the agent
            in Talking with no reservation — there is no record to distinguish
            it from a stranded one, so the GENEROUS time ceiling below is what
            protects those calls.
          - ``activity_changed_at`` must be older than
            ``connect.queue.max_talk_seconds`` (default 14400 = 4h) so a
            real long call is never cut short.
        """
        talking = self.env.ref(
            'connect.activity_talking', raise_if_not_found=False)
        if not talking:
            return
        acw = self.env.ref(
            'connect.activity_acw', raise_if_not_found=False)
        ready = self.env.ref(
            'connect.activity_ready', raise_if_not_found=False)
        target = acw or ready
        if not target:
            return
        max_talk = int(self.env['ir.config_parameter'].sudo().get_param(
            'connect.queue.max_talk_seconds', '14400'))
        cutoff = fields.Datetime.now() - timedelta(seconds=max_talk)
        try:
            candidates = self.search([
                ('activity_id', '=', talking.id),
                ('activity_changed_at', '<', cutoff),
            ])
        except (psycopg2.InterfaceError, psycopg2.OperationalError) as e:
            _logger.warning(
                '[reconciler] event=stuck_talking_db_unavailable '
                'detail=%s; next tick will retry', e)
            return
        for agent in candidates:
            open_res = self.env['connect.task.reservation'].sudo().search_count([
                ('agent_id', '=', agent.id),
                ('state', 'in', ('offered', 'accepted')),
            ])
            if open_res:
                # Genuinely live queue call — never force-wrap.
                continue
            try:
                with self.env.cr.savepoint():
                    agent._apply_transition(
                        target.id, source='reconciler', allow_no_reason=True)
                _logger.warning(
                    '[reconciler] event=stuck_talking_reconciled agent_id=%s '
                    'max_talk_seconds=%s target=%s',
                    agent.id, max_talk, target.name)
            except Exception:
                _logger.exception(
                    '[reconciler] event=stuck_talking_failed agent_id=%s',
                    agent.id)

    def _reconcile_stale_ready(self):
        """Transition stale-Ready agents to Offline.

        An assignable (category 'available') activity has no timeout and is
        excluded from both sweeps above, so an agent whose browser crashed
        while Ready remained a dispatch candidate forever, silently eating
        offers. This sweep flips them Offline — a real state transition, NOT
        a hidden candidacy filter — deliberately:

          - can_be_assigned is the single eligibility truth the dispatcher
            reads; a parallel exclusion rule would make the wallboard say
            "Ready" while dispatch disagrees (dual-path, AP-002).
          - Offline is honest and visible: supervisors see the staffing gap
            (the actual root cause of queue abandonment), and the agent's
            own softphone learns via the activity_changed bus event.
          - Recovery is one click (Ready) or automatic via login() when the
            softphone re-registers. A truly present agent is never flipped:
            their websocket presence refreshes ~every 60s.

        Liveness = the freshest of mail.presence.last_poll (core websocket
        heartbeat; validated against /mnt/19/odoo/addons/mail/models/
        mail_presence.py — one row per user, autovacuumed after 12h idle),
        connect_user.presence_updated (softphone events), and
        activity_changed_at (the transition itself, a grace window). All
        reads; connect_user gets no new write traffic (F-06).

        Target is Offline, not Not Ready: stale presence means "session
        gone", and Not Ready both requires a reason and implies a present
        human. _apply_transition's non-busy/transitory branch revokes any
        open reservation so a mid-flight offer is re-dispatched instead of
        ringing a corpse to timeout.
        """
        offline = self.env.ref(
            'connect.activity_offline', raise_if_not_found=False)
        if not offline:
            return
        now = fields.Datetime.now()
        try:
            candidates = self.search([
                ('activity_id.can_be_assigned', '=', True),
                ('ready_liveness_timeout_seconds', '>', 0),
            ])
        except (psycopg2.InterfaceError, psycopg2.OperationalError) as e:
            _logger.warning(
                '[reconciler] event=stale_ready_db_unavailable '
                'detail=%s; next tick will retry', e)
            return
        if not candidates:
            return
        # One batched read of websocket presence for every candidate's Odoo
        # user (unique-indexed per user, see mail_presence.py).
        poll_by_user = {}
        odoo_user_ids = candidates.mapped('user_id').ids
        if odoo_user_ids:
            for row in self.env['mail.presence'].sudo().search_read(
                    [('user_id', 'in', odoo_user_ids)],
                    ['user_id', 'last_poll']):
                poll_by_user[row['user_id'][0]] = row['last_poll']
        for agent in candidates:
            stamps = [
                agent.activity_changed_at,
                agent.connect_user_id.presence_updated,
                poll_by_user.get(agent.user_id.id),
            ]
            latest = max((s for s in stamps if s), default=None)
            if latest and now - latest < timedelta(
                    seconds=agent.ready_liveness_timeout_seconds):
                continue
            try:
                # Per-agent savepoint, same rationale as the sweeps above.
                # Everything before the first savepoint in this method is a
                # read, so no dirty row can turn a serialization failure
                # into an unrollbackable 25P02 here.
                with self.env.cr.savepoint():
                    agent._apply_transition(
                        offline.id, source='reconciler', allow_no_reason=True)
                _logger.warning(
                    '[reconciler] event=stale_ready_reconciled agent_id=%s '
                    'last_signal=%s timeout=%s',
                    agent.id, latest,
                    agent.ready_liveness_timeout_seconds)
            except Exception:
                _logger.exception(
                    '[reconciler] event=stale_ready_failed agent_id=%s',
                    agent.id)

    @api.model
    def _cron_sync_meeting_activity(self):
        """Auto-manage "In Meeting" activity from active busy calendar events.

        Runs every minute. For agents with auto_observe_meetings=True:
        - If a busy calendar.event is currently active (start ≤ now ≤ stop)
          and the agent is NOT already in a busy/transitory/offline state,
          transition them to the "In Meeting" activity.
        - If the agent IS in "In Meeting" but no qualifying event remains,
          transition them back to Ready.

        Uses _apply_transition directly (not set_activity) so source='calendar'
        appears in the activity log and allow_no_reason=True avoids blocking
        on reason validation. The advisory lock inside _apply_transition
        serializes against concurrent manual or dispatcher transitions.

        Skips busy/transitory/offline agents to never interrupt a live call,
        reserved offer, or a logged-out agent.
        """
        in_meeting = self.env.ref(
            'connect.activity_in_meeting', raise_if_not_found=False)
        ready = self.env.ref(
            'connect.activity_ready', raise_if_not_found=False)
        if not in_meeting or not ready:
            return

        agents = self.search([('auto_observe_meetings', '=', True)])
        if not agents:
            return

        # Collect partner IDs for all qualifying agents in one pass.
        partner_to_agent = {}
        for agent in agents:
            partner = agent.connect_user_id.user_id.partner_id
            if partner:
                partner_to_agent[partner.id] = agent

        if not partner_to_agent:
            return

        now = fields.Datetime.now()

        # Single query: calendar attendees whose event is currently active,
        # busy, and not declined — scoped to only our agent partners.
        in_meeting_partners = set(
            self.env['calendar.attendee'].search([
                ('partner_id', 'in', list(partner_to_agent.keys())),
                ('event_id.show_as', '=', 'busy'),
                ('event_id.start', '<=', now),
                ('event_id.stop', '>=', now),
                ('state', '!=', 'declined'),
            ]).partner_id.ids
        )

        for partner_id, agent in partner_to_agent.items():
            currently_in_meeting = agent.activity_id.id == in_meeting.id
            should_be_in_meeting = partner_id in in_meeting_partners

            if should_be_in_meeting and not currently_in_meeting:
                # Respect agents that are on a call, reserved, ringing, or
                # offline — the meeting state must not interrupt those flows.
                if agent.activity_id.category not in ('busy', 'transitory', 'offline'):
                    try:
                        with self.env.cr.savepoint():
                            agent._apply_transition(
                                in_meeting.id,
                                source='calendar',
                                allow_no_reason=True,
                            )
                    except Exception:
                        _logger.exception(
                            '[calendar] event=in_meeting_set_failed agent_id=%s',
                            agent.id)

            elif not should_be_in_meeting and currently_in_meeting:
                # Meeting ended — restore to Ready.
                try:
                    with self.env.cr.savepoint():
                        agent._apply_transition(
                            ready.id,
                            source='calendar',
                            allow_no_reason=True,
                        )
                except Exception:
                    _logger.exception(
                        '[calendar] event=in_meeting_clear_failed agent_id=%s',
                        agent.id)
                continue
