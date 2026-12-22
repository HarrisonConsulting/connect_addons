# -*- coding: utf-8 -*-
"""connect.workflow — named bundle of routing rules + aging policy.

A workflow is attached to one or more queues (queue.workflow_id) OR
flagged is_global=True (evaluates after queue-specific workflows).

Engine entry points:
  - _compute_effective_priority(task) -> (eff_priority, trace, side_effects)
       Pure compute, no writes. Used by:
         * dispatcher.dispatch_task on task create
         * dispatcher.dispatch_for_agent overflow eligibility
         * task.reservation._close re-dispatch
         * _cron_recompute_effective_priority (aging tick)
         * connect.workflow.simulation wizard
  - apply_workflow_to_task(task, write=True) -> dict
       Computes + writes effective_priority + priority_trace +
       priority_recomputed_at; emits side-effects (move_to_queue,
       skill injection); emits bus event for live admin views.
  - _cron_recompute_effective_priority()
       Sweeps pending tasks; re-applies engine; logs aggregate metrics.

Aging is a synthetic last-step contributor: linear step-per-period boost
capped at aging_max_boost. Stored-with-cron was chosen over
compute-on-read for predictable dispatcher read performance.
"""

import logging
import threading
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)

# Cap on priority_trace length per task — older entries rotated out so the
# JSON column doesn't grow unbounded over a long-lived task.
_TRACE_MAX_ENTRIES = 50

# Aging cron batch size — chunk commits keep row locks short and stop
# any single tick from holding a transaction across the whole pending set.
_AGING_BATCH_SIZE = 200

# Thread-local counters flushed by the metrics writer cron.
# Tracks: aging_boost_avg, overflow_dispatches_1h, interflow_moves_1h,
# rules_evaluated_per_minute. Counters are reset on each metric flush;
# `flush_engine_counters` is called from the dispatcher_metric writer.
_engine_counters = threading.local()


def _bump_counter(name, by=1):
    bucket = getattr(_engine_counters, 'bucket', None)
    if bucket is None:
        bucket = {}
        _engine_counters.bucket = bucket
    bucket[name] = bucket.get(name, 0) + by


def flush_engine_counters():
    """Return + clear the thread-local engine counter bucket.

    Called by health._cron_dispatch_metrics so per-minute dispatcher
    rows include rules_evaluated, overflow_dispatches, interflow_moves,
    aging_boost_sum (averaged in the metric writer).
    """
    bucket = getattr(_engine_counters, 'bucket', None) or {}
    _engine_counters.bucket = {}
    return bucket


# ----------------------------------------------------------------------
# Default-workflow seed helper — single source of truth for
# pre-migrate.py, post_init_hook, and the queue create() override.
# ----------------------------------------------------------------------

def seed_default_workflow_for_queue(env, queue):
    """Create + assign a default workflow on `queue` if it has none.

    Idempotent. Returns the workflow record (existing or new).
    """
    if queue.workflow_id:
        return queue.workflow_id
    wf = env['connect.workflow'].sudo().create({
        'name': f'{queue.name} Default Workflow',
        'is_global': False,
        'aging_enabled': True,
        'aging_period_seconds': 60,
        'aging_step': 1,
        'aging_max_boost': 1000,
        'active': True,
    })
    queue.sudo().write({'workflow_id': wf.id})
    return wf


class ConnectWorkflow(models.Model):
    _name = 'connect.workflow'
    _description = 'Connect Workflow (Routing Rules)'
    _order = 'sequence, id'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    name = fields.Char(
        required=True, translate=True, tracking=True,
        help='Operator-facing workflow name.',
    )
    sequence = fields.Integer(
        default=10,
        help='Evaluation order across multiple workflows on the same queue.',
    )
    is_global = fields.Boolean(
        default=False, tracking=True,
        help='If True, evaluated for every task system-wide AFTER the '
             'queue-specific workflow.',
    )
    queue_ids = fields.One2many(
        'connect.queue', 'workflow_id',
        string='Queues using this workflow',
    )
    rule_ids = fields.One2many(
        'connect.workflow.rule', 'workflow_id',
        string='Rules',
    )

    # Aging — per-workflow defaults
    aging_enabled = fields.Boolean(
        default=True, tracking=True,
        help='Apply linear priority boost as a function of waiting time.',
    )
    aging_period_seconds = fields.Integer(
        default=60, tracking=True,
        help='Apply aging_step boost every N waiting seconds.',
    )
    aging_step = fields.Integer(
        default=1, tracking=True,
        help='Priority boost per aging period.',
    )
    aging_max_boost = fields.Integer(
        default=1000, tracking=True,
        help='Cap on cumulative aging boost.',
    )

    active = fields.Boolean(
        default=True, tracking=True,
        help='Disable to skip without deleting.',
    )

    # Read by dispatcher._rank_candidates for last-agent routing.
    prefer_last_agent_within_days = fields.Integer(
        default=0, tracking=True,
        help='Soft last-agent preference window in days. 0 disables. '
             'When >0, the dispatcher promotes the most recent agent who '
             'handled this caller (queue-scoped) to the head of the '
             'candidate list iff they are currently eligible.',
    )

    _aging_period_positive = models.Constraint(
        'CHECK(aging_period_seconds > 0)',
        'Aging period must be positive.',
    )

    @api.constrains('aging_step', 'aging_max_boost')
    def _check_aging_non_negative(self):
        for wf in self:
            if wf.aging_step < 0:
                raise ValidationError(_(
                    'aging_step must be >= 0.'))
            if wf.aging_max_boost < 0:
                raise ValidationError(_(
                    'aging_max_boost must be >= 0.'))

    # Revalidate child rules whose move_to_queue_id constraint
    # depends on the workflow's is_global flag whenever the flag is
    # toggled. The rule-side @api.constrains only fires when the rule
    # itself changes; flip is_global in isolation and stale invalid
    # rules slip through.
    def write(self, vals):
        res = super().write(vals)
        if 'is_global' in vals:
            for wf in self:
                # Triggers _check_global_no_move_to_queue on each rule.
                wf.rule_ids._check_global_no_move_to_queue()
        return res

    # ------------------------------------------------------------------
    # Aging compute
    # ------------------------------------------------------------------

    def compute_aging_boost(self, task):
        """Linear step-per-period boost capped at aging_max_boost.

        Returns 0 when aging is disabled, the task has no entered_at, or
        the period elapsed is < 1.
        """
        self.ensure_one()
        if not self.aging_enabled or not task.entered_at:
            return 0
        period = self.aging_period_seconds or 0
        if period <= 0:
            return 0
        wait = (fields.Datetime.now() - task.entered_at).total_seconds()
        if wait <= 0:
            return 0
        periods = int(wait // period)
        boost = periods * (self.aging_step or 0)
        cap = self.aging_max_boost or 0
        if cap and boost > cap:
            return cap
        return boost

    # ------------------------------------------------------------------
    # Engine
    # ------------------------------------------------------------------

    @api.model
    def _virtual_field_context(self, task, queue_cache=None):
        """Compute the virtual-field overlay used in domain evaluation.

        Fields: wait_seconds, queue_strategy, agent_count_ready,
        queue_pending_count, caller_is_vip, time_of_day, day_of_week.

        When iterating many tasks on the same queue (aging cron), pass
        `queue_cache` keyed by queue_id so the per-queue
        agent_count_ready / queue_pending_count are computed once.
        """
        now = fields.Datetime.now()
        wait_seconds = 0
        if task.entered_at:
            wait_seconds = int((now - task.entered_at).total_seconds())
        queue = task.queue_id
        queue_strategy = queue.strategy if queue else False
        agent_count_ready = 0
        queue_pending_count = 0
        if queue:
            cached = (queue_cache or {}).get(queue.id) if queue_cache else None
            if cached is not None:
                agent_count_ready = cached['agent_count_ready']
                queue_pending_count = cached['queue_pending_count']
            else:
                agent_count_ready, queue_pending_count = (
                    self._queue_metrics(queue))
                if queue_cache is not None:
                    queue_cache[queue.id] = {
                        'agent_count_ready': agent_count_ready,
                        'queue_pending_count': queue_pending_count,
                    }
        # caller_is_vip: defensive — older Odoo versions lack a partner
        # link on the task; check getattr first.
        caller_is_vip = False
        partner = getattr(task, 'caller_partner_id', False)
        if partner:
            caller_is_vip = bool(getattr(partner, 'is_vip', False))
        # EWT virtual so callback-offer rules can express
        # ``[('ewt_seconds', '>=', queue.callback_offer_threshold_seconds)]``.
        ewt_seconds_virtual = int(queue.ewt_seconds or 0) if queue else 0
        return {
            'wait_seconds': wait_seconds,
            'queue_strategy': queue_strategy,
            'agent_count_ready': agent_count_ready,
            'queue_pending_count': queue_pending_count,
            'caller_is_vip': caller_is_vip,
            'time_of_day': now.hour,
            'day_of_week': now.weekday(),
            'ewt_seconds': ewt_seconds_virtual,
        }

    @api.model
    def _queue_metrics(self, queue):
        """Return (agent_count_ready, queue_pending_count) for `queue`.

        Pulled out of `_virtual_field_context` so the aging cron can
        precompute one row per queue and amortize the agent + task
        searches across N tasks on that queue.
        """
        try:
            AQ = self.env['connect.agent.queue'].sudo()
            aqs = AQ.search([
                ('queue_id', '=', queue.id),
                ('enabled', '=', True),
            ])
            agents = aqs.mapped('agent_id')
            agent_count_ready = sum(
                1 for a in agents
                if a.activity_id and a.activity_id.can_be_assigned)
            queue_pending_count = self.env['connect.task'].sudo().search_count([
                ('queue_id', '=', queue.id),
                ('state', '=', 'pending'),
            ])
            return agent_count_ready, queue_pending_count
        except Exception:
            _logger.exception(
                '[workflow] event=virtual_field_compute_failed '
                'queue_id=%s', queue.id)
            return 0, 0

    @api.model
    def _workflows_for_task(self, task):
        """Return per-queue workflow + global workflows in evaluation order."""
        wfs = self.env['connect.workflow']
        if task.queue_id and task.queue_id.workflow_id:
            wfs |= task.queue_id.workflow_id
        # Global workflows evaluate AFTER per-queue workflows.
        globals_ = self.search([
            ('is_global', '=', True),
            ('active', '=', True),
        ], order='sequence, id')
        wfs |= globals_
        return wfs

    @api.model
    def _compute_effective_priority(self, task, virtuals=None,
                                    queue_cache=None):
        """Run rule engine + aging for `task`. Returns (priority, trace, fx).

        Pure compute — no writes. `fx` is a dict of side-effects:
            move_to_queue_id: int or False
            additional_eligible_queue_ids: set[int]
            require_skill_ids: set[int]
            require_skill_level: str (level applied via inject_skill_level
                of the firing rule; '3' fallback)
            terminal_rule_id: int or False (for diagnostics)

        The caller may pass `virtuals` (simulation wizard synthetic mode)
        or `queue_cache` (aging cron amortization). When `virtuals` is
        None, it is computed from the task.

        The caller decides whether to write the priority/trace and apply
        side-effects (apply_workflow_to_task does both; the simulator
        just renders the trace).
        """
        if not task:
            return 0, [], {
                'move_to_queue_id': False,
                'additional_eligible_queue_ids': set(),
                'require_skill_ids': set(),
                'require_skill_level': '3',
                'terminal_rule_id': False,
                'offer_callback': False,
            }
        base = task.priority or 0
        running = base
        trace = []
        side_fx = {
            'move_to_queue_id': False,
            'additional_eligible_queue_ids': set(),
            'require_skill_ids': set(),
            'require_skill_level': '3',
            'terminal_rule_id': False,
            'offer_callback': False,
        }
        if virtuals is None:
            virtuals = self._virtual_field_context(
                task, queue_cache=queue_cache)
        wfs = self._workflows_for_task(task)
        halt = False

        for wf in wfs:
            if halt:
                break
            # Tiebreak equal-sequence rules by id for determinism.
            for rule in wf.rule_ids.sorted(
                    key=lambda r: (r.sequence, r.id)):
                if not rule.enabled:
                    continue
                _bump_counter('rules_evaluated')
                try:
                    matched = rule._matches(task, virtuals)
                except Exception:
                    _logger.exception(
                        '[workflow] event=rule_invalid rule_id=%s '
                        'reason=match_exception', rule.id)
                    matched = False
                _logger.debug(
                    '[workflow] event=rule_eval task_id=%s workflow_id=%s '
                    'rule_id=%s matched=%s priority_before=%s',
                    task.id, wf.id, rule.id, matched, running)
                if not matched:
                    continue
                priority_before = running
                # Apply priority adjustments. Explicit Boolean toggles
                # so a floor/ceiling of 0 is a legitimate effect.
                running += rule.priority_boost or 0
                if rule.has_priority_floor and running < rule.set_priority_floor:
                    running = rule.set_priority_floor
                if (rule.has_priority_ceiling
                        and running > rule.set_priority_ceiling):
                    running = rule.set_priority_ceiling
                # Accumulate side-effects.
                if rule.additional_eligible_queue_ids:
                    side_fx['additional_eligible_queue_ids'] |= set(
                        rule.additional_eligible_queue_ids.ids)
                if rule.require_all_skills:
                    side_fx['require_skill_ids'] |= set(
                        rule.require_all_skills.ids)
                    # Prefer the firing rule's level. Last-rule-wins
                    # for level if multiple rules inject overlapping
                    # skills; the highest-sequence rule's level applies.
                    side_fx['require_skill_level'] = (
                        rule.inject_skill_level or '3')
                if rule.move_to_queue_id and not task.escalated:
                    # Bridge tasks refuse interflow — moving a bridged call
                    # mid-bridge would orphan the Twilio conference.
                    if task.is_bridge:
                        _logger.warning(
                            '[workflow] event=interflow_blocked task_id=%s '
                            'rule_id=%s reason=bridge_task',
                            task.id, rule.id)
                    else:
                        side_fx['move_to_queue_id'] = (
                            rule.move_to_queue_id.id)
                if rule.offer_callback:
                    side_fx['offer_callback'] = True
                trace.append({
                    'rule_id': rule.id,
                    'rule_name': rule.name,
                    'workflow_id': wf.id,
                    'workflow_name': wf.name,
                    'matched_at': fields.Datetime.now().isoformat(),
                    'priority_before': priority_before,
                    'priority_after': running,
                    'effect_delta': running - priority_before,
                    'terminal': bool(rule.terminal),
                })
                # Per-rule match log demoted to DEBUG; the per-task
                # priority_recompute aggregate (apply_workflow_to_task)
                # carries the INFO-level summary.
                _logger.debug(
                    '[workflow] event=rule_eval task_id=%s rule_id=%s '
                    'matched=1 effect_delta=%s priority_after=%s',
                    task.id, rule.id, running - priority_before, running)
                if rule.terminal:
                    side_fx['terminal_rule_id'] = rule.id
                    halt = True
                    break

        # Aging contribution — applied LAST so explicit rules dominate.
        # Compose per-queue and global aging; take the max so a
        # global aging policy can act as a backstop without forcing
        # every queue to opt in. The contributing workflow id is recorded
        # in the trace for diagnostics.
        per_queue_wf = (task.queue_id.workflow_id
                        if task.queue_id else False)
        per_queue_boost = 0
        if per_queue_wf and per_queue_wf.aging_enabled:
            per_queue_boost = per_queue_wf.compute_aging_boost(task)
        global_boost = 0
        global_wf = False
        for wf in wfs:
            if not wf.is_global or not wf.aging_enabled:
                continue
            candidate = wf.compute_aging_boost(task)
            if candidate > global_boost:
                global_boost = candidate
                global_wf = wf
        aging_boost = max(per_queue_boost, global_boost)
        contributing_wf = (
            per_queue_wf if per_queue_boost >= global_boost
            else global_wf)
        if aging_boost and contributing_wf:
            running += aging_boost
            trace.append({
                'rule_id': False,
                'rule_name': '[aging]',
                'workflow_id': contributing_wf.id,
                'workflow_name': contributing_wf.name,
                'matched_at': fields.Datetime.now().isoformat(),
                'priority_before': running - aging_boost,
                'priority_after': running,
                'effect_delta': aging_boost,
                'terminal': False,
            })
        return running, trace, side_fx

    @api.model
    def _trim_trace(self, trace):
        """Keep non-aging entries intact; only deduplicate consecutive
        aging entries with identical delta and trim aging-only tail when
        we exceed _TRACE_MAX_ENTRIES.
        """
        if not trace:
            return trace
        # Dedup consecutive aging entries with the same delta — only the
        # most recent aging entry per (workflow, delta) run is informative.
        compacted = []
        for entry in trace:
            if (entry.get('rule_id') is False
                    and compacted
                    and compacted[-1].get('rule_id') is False
                    and compacted[-1].get('workflow_id') == entry.get(
                        'workflow_id')
                    and compacted[-1].get('effect_delta') == entry.get(
                        'effect_delta')):
                # Replace the previous aging entry — keep timestamp fresh.
                compacted[-1] = entry
                continue
            compacted.append(entry)
        if len(compacted) <= _TRACE_MAX_ENTRIES:
            return compacted
        # Over the cap: keep all rule-fired (rule_id truthy) entries plus
        # the most recent aging entries until we hit the cap.
        rule_entries = [t for t in compacted if t.get('rule_id')]
        aging_entries = [t for t in compacted if not t.get('rule_id')]
        room = _TRACE_MAX_ENTRIES - len(rule_entries)
        if room <= 0:
            return rule_entries[-_TRACE_MAX_ENTRIES:]
        return rule_entries + aging_entries[-room:]

    @api.model
    def apply_workflow_to_task(self, task, write=True, queue_cache=None):
        """Compute + persist effective_priority and apply side-effects.

        Returns dict with priority, trace, fx for diagnostics.
        Emits structured logs and a bus event on priority change.
        """
        if not task:
            return {}
        before = task.effective_priority or 0
        priority, trace, fx = self._compute_effective_priority(
            task, queue_cache=queue_cache)
        # Smart trace trimming preserves rule history.
        trace = self._trim_trace(trace)
        if write:
            # Skill injection is idempotent and runs regardless of
            # priority change — a re-evaluation may surface a newly-
            # added rule whose skills must apply even if the numeric
            # priority happened to not move.
            if fx['require_skill_ids']:
                self._inject_required_skills(
                    task, fx['require_skill_ids'],
                    fx.get('require_skill_level', '3'))
            # Only write priority/trace when something actually
            # changed. Saves DB churn AND prevents bus storms when the
            # engine evaluates a task whose effective state did not move.
            current_trace = task.priority_trace or []
            if priority != before or current_trace != trace:
                vals = {
                    'effective_priority': priority,
                    'priority_trace': trace,
                    'priority_recomputed_at': fields.Datetime.now(),
                }
                try:
                    task.write(vals)
                except Exception:
                    _logger.exception(
                        '[workflow] event=priority_write_failed task_id=%s',
                        task.id)
            # Interflow — change queue if effect set and not bridge.
            mv = fx.get('move_to_queue_id')
            if mv and not task.escalated and not task.is_bridge:
                self._apply_interflow(task, mv, fx.get('terminal_rule_id'))
                _bump_counter('interflow_moves')
            # Write only when state actually changes (avoid churn / no
            # spurious INFO logs on idempotent re-runs).
            if fx.get('offer_callback') and not task.callback_offer_eligible:
                try:
                    task.write({'callback_offer_eligible': True})
                    _bump_counter('callback_offers_extended')
                    threshold = (
                        task.queue_id.callback_offer_threshold_seconds
                        if task.queue_id else 0)
                    _logger.info(
                        '[workflow] event=callback_offer task_id=%s '
                        'queue_id=%s ewt_seconds=%s threshold=%s',
                        task.id, task.queue_id.id,
                        task.queue_id.ewt_seconds if task.queue_id else 0,
                        threshold)
                except Exception:
                    _logger.exception(
                        '[workflow] event=callback_offer_write_failed '
                        'task_id=%s', task.id)
        rule_count_fired = sum(1 for t in trace if t.get('rule_id'))
        aging_boost = sum(
            t['effect_delta'] for t in trace
            if t.get('rule_id') is False)
        if aging_boost:
            _bump_counter('aging_boost_total', aging_boost)
            _bump_counter('aging_boost_samples')
        # Priority_recompute INFO only when priority actually changed;
        # a no-op recompute is DEBUG-level noise.
        if priority != before:
            _logger.info(
                '[workflow] event=priority_recompute task_id=%s before=%s '
                'after=%s aging_boost=%s rule_count_fired=%s',
                task.id, before, priority, aging_boost, rule_count_fired)
        else:
            _logger.debug(
                '[workflow] event=priority_recompute task_id=%s before=%s '
                'after=%s aging_boost=%s rule_count_fired=%s',
                task.id, before, priority, aging_boost, rule_count_fired)
        # Bus emit only on actual change.
        if write and priority != before and task.queue_id:
            self._emit_priority_changed_bus(task, before, priority)
        return {
            'priority': priority,
            'trace': trace,
            'fx': fx,
        }

    @api.model
    def _inject_required_skills(self, task, skill_ids, level_min='3'):
        """Add task.required_skill_ids rows for any missing skill ids.

        Idempotent: skips skills already required. level_min is plumbed
        from the firing rule's inject_skill_level.
        """
        if not skill_ids:
            return
        existing = set(task.required_skill_ids.mapped('skill_id').ids)
        Required = self.env['connect.task.required.skill'].sudo()
        for sid in skill_ids:
            if sid in existing:
                continue
            try:
                Required.create({
                    'task_id': task.id,
                    'skill_id': sid,
                    'level_min': level_min or '3',
                })
            except Exception:
                _logger.exception(
                    '[workflow] event=skill_inject_failed task_id=%s '
                    'skill_id=%s', task.id, sid)

    @api.model
    def _apply_interflow(self, task, target_queue_id, rule_id):
        """Move a task to a different queue (interflow).

        Preserves entered_at (escalation, not new arrival). Flags
        escalated=True so subsequent re-evaluation does not loop.
        """
        if not target_queue_id:
            return
        if task.queue_id.id == target_queue_id:
            return
        from_q = task.queue_id.id
        try:
            task.write({
                'queue_id': target_queue_id,
                'escalated': True,
            })
        except Exception:
            _logger.exception(
                '[workflow] event=interflow_failed task_id=%s '
                'from_queue=%s to_queue=%s',
                task.id, from_q, target_queue_id)
            return
        _logger.info(
            '[workflow] event=interflow_move task_id=%s '
            'from_queue_id=%s to_queue_id=%s rule_id=%s',
            task.id, from_q, target_queue_id, rule_id)

    @api.model
    def _emit_priority_changed_bus(self, task, before, after):
        """Emit a bus message on the queue channel for the supervisor view.

        Postcommit so listeners only see committed state. Failures here
        are logged but never block the priority write.
        """
        if not task.queue_id:
            return
        env = self.env
        channel = f"connect_queue_{task.queue_id.id}"
        payload = {
            'task_id': task.id,
            'queue_id': task.queue_id.id,
            'priority_before': before,
            'priority_after': after,
        }

        def _emit():
            try:
                env['bus.bus']._sendone(
                    channel, 'priority_changed', payload)
            except Exception:
                _logger.exception(
                    '[workflow] event=bus_emit_failed task_id=%s', task.id)
        try:
            self.env.cr.postcommit.add(_emit)
        except Exception:
            _logger.exception(
                '[workflow] event=postcommit_register_failed task_id=%s',
                task.id)

    # ------------------------------------------------------------------
    # Aging cron
    # ------------------------------------------------------------------

    @api.model
    def _cron_recompute_effective_priority(self):
        """Sweep pending tasks; re-apply engine; log aggregate metrics.

        1-minute cadence; only writes when priority changes to keep DB
        churn proportional to actual aging activity. queue_cache
        amortizes per-queue agent_count_ready / queue_pending_count.
        Chunked commits cap row-lock duration; the runner can preempt.

        Heartbeat written to ir.config_parameter for health check.
        """
        start = fields.Datetime.now()
        Task = self.env['connect.task'].sudo()
        # Bounded, oldest first. Aging matters most for the callers who have
        # waited longest, so a capped run still reprices the right end of the
        # queue. Unbounded, this recomputed every pending task every 60s,
        # which is cheap on a healthy queue and quadratic-feeling on a
        # backlogged one -- precisely when the cron most needs to finish.
        batch = int(self.env['ir.config_parameter'].sudo().get_param(
            'connect_enqueue.priority_recompute_batch', '1000'))
        pending = Task.search(
            [('state', '=', 'pending')], order='entered_at, id', limit=batch)
        if len(pending) == batch:
            _logger.warning(
                '[workflow] event=priority_recompute_batch_capped limit=%s '
                'reason=more_pending_tasks_remain', batch)
        repriced = 0
        max_boost = 0
        # Precompute per-queue metrics once per queue to amortize the
        # agent + task searches across all tasks on that queue.
        queue_cache = {}
        for q in pending.mapped('queue_id'):
            agent_count_ready, queue_pending_count = self._queue_metrics(q)
            queue_cache[q.id] = {
                'agent_count_ready': agent_count_ready,
                'queue_pending_count': queue_pending_count,
            }
        # Chunked commit checkpoints. The first chunk inherits the
        # outer transaction (test runners and `gdo shell` invocations
        # don't expect a hard commit); subsequent chunks commit between
        # batches when the cron runs in the worker.
        # Odoo 19 removed Registry.in_test_mode(); test_enable context
        # flag is the durable signal. Cron worker invocations never set
        # test_enable, so production batched-commit behavior is preserved.
        in_test_mode = bool(self.env.context.get('test_enable'))
        for batch_start in range(0, len(pending), _AGING_BATCH_SIZE):
            batch = pending[batch_start:batch_start + _AGING_BATCH_SIZE]
            for task in batch:
                try:
                    before = task.effective_priority or 0
                    result = self.apply_workflow_to_task(
                        task, write=True, queue_cache=queue_cache)
                    after = result.get('priority', before)
                    if after != before:
                        repriced += 1
                    aging_entries = [
                        t for t in result.get('trace', [])
                        if t.get('rule_id') is False]
                    if aging_entries:
                        boost = aging_entries[-1].get('effect_delta', 0)
                        if boost > max_boost:
                            max_boost = boost
                except Exception:
                    _logger.exception(
                        '[workflow] event=aging_tick_failed task_id=%s',
                        task.id)
            # Commit between batches when running in real worker so the
            # cron doesn't hold one giant transaction across thousands of
            # rows. Tests run under TransactionCase; skip the commit there.
            if (batch_start + _AGING_BATCH_SIZE < len(pending)
                    and not in_test_mode):
                try:
                    self.env.cr.commit()
                except Exception:
                    _logger.exception(
                        '[workflow] event=aging_tick_commit_failed '
                        'batch_offset=%s', batch_start)
        duration_ms = int(
            (fields.Datetime.now() - start).total_seconds() * 1000)
        _logger.info(
            '[workflow] event=aging_tick tasks_repriced=%s '
            'max_boost_applied=%s duration_ms=%s '
            'pending_count=%s',
            repriced, max_boost, duration_ms, len(pending))
        # Heartbeat for health check.
        try:
            self.env['ir.config_parameter'].sudo().set_param(
                'connect_enqueue.aging_cron_last_run',
                fields.Datetime.now().isoformat())
        except Exception:
            _logger.exception(
                '[workflow] event=heartbeat_write_failed')
        return repriced

    # ------------------------------------------------------------------
    # Simulation — pure read for the wizard
    # ------------------------------------------------------------------

    def simulate(self, task_id, virtuals_override=None):
        """Run the engine against `task_id` and return the trace.

        Pure: writes nothing. `virtuals_override` lets the wizard test
        rules under synthetic field values.
        """
        self.ensure_one()
        task = self.env['connect.task'].browse(task_id)
        if not task.exists():
            raise ValidationError(_(
                'Task id=%(tid)s does not exist.', tid=task_id))
        priority, trace, fx = self._compute_effective_priority(
            task, virtuals=virtuals_override)
        _logger.info(
            '[workflow] event=simulation workflow_id=%s task_ref=%s '
            'final_priority=%s rule_count=%s',
            self.id, task.id, priority, len(trace))
        return {
            'priority': priority,
            'trace': trace,
            'fx': {
                'move_to_queue_id': fx.get('move_to_queue_id'),
                'additional_eligible_queue_ids':
                    list(fx.get('additional_eligible_queue_ids') or []),
                'require_skill_ids':
                    list(fx.get('require_skill_ids') or []),
                'require_skill_level': fx.get('require_skill_level', '3'),
                'terminal_rule_id': fx.get('terminal_rule_id'),
            },
        }

    def action_open_simulation(self):
        """Admin form button: open the simulation wizard."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Simulate Workflow'),
            'res_model': 'connect.workflow.simulation',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_workflow_id': self.id,
            },
        }
