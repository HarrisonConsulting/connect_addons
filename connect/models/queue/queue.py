# -*- coding: utf-8 -*-

import json
import logging
from datetime import timedelta
from odoo import fields, models, api, _

from odoo.addons.connect.tools import carrier as neutral

# Single advisory-lock namespace across bridge, agent transitions, and
# dispatcher. ASCII 'CENQ'. Importing the source of truth from agent.py
# prevents drift; tests that import AGENT_LOCK_NAMESPACE from here
# keep working via the alias below.
from .agent import LOCK_NS as AGENT_LOCK_NAMESPACE  # noqa: F401

logger = logging.getLogger(__name__)

DEFAULT_OVERFLOW_MESSAGE = (
    'We apologize, but all agents are currently unavailable. '
    'Please try again later.'
)

# What the queue says to a caller when no recording is configured for it.
# A carrier speaks these with its own voice; connect_pbx replaces them with
# the operator's recordings.
QUEUE_PROMPTS = {
    'greeting': (
        'Thank you for calling. All of our agents are currently busy. '
        'Please hold and the next available agent will assist you.'),
    'next_in_line': 'You are next in line.',
    'position': 'You are number {position} in the queue.',
    'please_hold': 'Please hold.',
    'overflow_hangup': DEFAULT_OVERFLOW_MESSAGE,
    'overflow_voicemail': 'Please leave a message after the tone.',
    'overflow_callback': 'All agents are unavailable right now.',
    'callback_pin_saved': (
        'Your position in the queue has been saved. We will send '
        'you a message with your P. I. N. Call back and enter '
        'your P. I. N. to rejoin at your saved position. '
        'Goodbye.'),
    'callback_saved': (
        'Your position in the queue has been saved. We will call '
        'you back when an agent is available. Thank you.'),
    'callback_offer': (
        'Estimated wait exceeds our threshold. '
        'Press 1 to receive a callback when an agent is '
        'available, or stay on the line.'),
    'welcome_back': (
        'Hello! An agent is now available to help you. '
        'Please hold while we connect you.'),
}


class Queue(models.Model):
    _name = 'connect.queue'
    _description = 'Queue'

    name = fields.Char(required=True, help='Display name for this queue')
    record_calls = fields.Boolean(help='If enabled, calls answered from this queue will be recorded')
    # ondelete='restrict' because connect.task denormalizes team_id via
    # stored related; deleting a team out from under live tasks would
    # orphan the snapshot. tracking=True is omitted because connect.queue
    # does not inherit mail.thread — reassignment audit lives on
    # connect.team.queue_ids via connect.team's mail.thread chatter.
    team_id = fields.Many2one(
        'connect.team', string='Team',
        ondelete='restrict', index=True,
        help='Owning team. Supervisors see only queues whose team is in '
             'their connect_team_ids. Nullable means visible to all '
             'supervisors (fallback when unassigned).')

    # Queue strategy and retry configuration
    strategy = fields.Selection([
        ('ring_all', 'Ring All'),
        ('round_robin', 'Round Robin'),
        ('longest_idle', 'Longest Idle'),
        ('least_recently_offered', 'Least Recently Offered'),
        ('weighted', 'Weighted / Preferred Agent'),
    ], string='Queue Strategy', default='longest_idle', required=True,
       help='Strategy for calling agents:\n'
            '- Ring All: Call all agents simultaneously (legacy; degrades '
            'to longest_idle for non-bridge tasks under the single-offer '
            'protocol)\n'
            '- Round Robin: Try agents one by one in rotation\n'
            '- Longest Idle: Call agent who has been idle longest\n'
            '- Least Recently Offered: Agent with the oldest last-offered '
            'timestamp\n'
            '- Weighted / Preferred Agent: Preferred agents ring first, '
            'then fall through by weight')
    retry_interval = fields.Integer('Retry Interval (seconds)', default=60,
                                    help='Time to wait before retrying to connect agents')

    # Maximum wait time and overflow
    max_wait_time = fields.Integer(
        string='Max Wait Time (seconds)', default=300,
        help='Maximum time a caller waits in queue before overflow action. 0 = unlimited.')
    max_dial_attempts = fields.Integer(
        string='Max Dial Attempts', default=50,
        help='Hard cap on how many agent-dial offers a single task may '
             'generate before the overflow action fires. Guards against a '
             'target that never answers (a deregistered SIP/client '
             'endpoint) being redialed at wire speed for the life of the '
             'caller leg. 0 = unlimited (not recommended).')
    overflow_action = fields.Selection([
        ('hangup', 'Hang Up with Message'),
        ('voicemail', 'Send to Voicemail'),
        ('callback', 'Offer Callback'),
    ], string='Overflow Action', default='hangup',
        help='Action to take when caller exceeds max wait time')
    # Callback configuration
    callback_mode = fields.Selection([
        ('pin_rejoin', 'PIN Rejoin'),
        ('direct_connect', 'Direct Connect'),
    ], string='Callback Mode', default='pin_rejoin',
       help='How to handle caller callbacks:\n'
            '- PIN Rejoin: Send PIN via SMS, caller dials back to rejoin at same position\n'
            '- Direct Connect: System calls customer back and bridges to agent')
    callback_pin_ttl_minutes = fields.Integer(
        'PIN TTL (minutes)', default=60,
        help='How long a callback PIN remains valid after delivery.')
    retry_callback_max_attempts = fields.Integer(
        'Callback Retry Attempts', default=3,
        help='How many times direct_connect will retry an unanswered outbound callback.')

    short_abandon_seconds = fields.Integer(
        'Short Abandon Threshold (seconds)', default=5,
        help='Abandonments within this window are not counted against '
             'service level attainment.')
    task_channel = fields.Selection(
        [('voice', 'Voice'),
         ('chat', 'Web Chat'),
         ('sms', 'SMS'),
         ('email', 'Email')],
        default='voice', required=True,
        help='Channel type for tasks created on this queue. The dispatcher '
             'routes each channel via connect.channel.handler.<channel>.')

    # ------------------------------------------------------------------
    # Non-voice queue settings
    # ------------------------------------------------------------------
    session_idle_timeout = fields.Integer(
        default=600,
        help='Seconds of conversation inactivity (chat/sms) or read '
             'silence (email) before auto-closing the task. Voice ignores '
             'this; voice tasks rely on carrier call-end events. Prefer '
             '``session_idle_timeout_per_channel`` for per-channel '
             'overrides; this scalar remains the fallback.')
    # Per-channel idle timeouts. JSON dict keyed by channel: {'voice': 0,
    # 'chat': 600, 'sms': 1800, 'email': 86400}. Empty/missing key falls
    # back to the scalar above, then to _DEFAULT_IDLE_TIMEOUTS in
    # conversation_session.py.
    session_idle_timeout_per_channel = fields.Json(
        default=lambda self: {
            'voice': 0,
            'chat': 600,
            'sms': 1800,
            'email': 86400,
        },
        help='Per-channel idle timeout (seconds). Email defaults to '
             '24h; chat 10m; sms 30m; voice 0 (uses carrier call-end). '
             'Reconciler reads this dict before the legacy scalar.')
    # Per-channel reservation timeouts. Voice's 30s is too short for
    # chat (typing pause) or email (async). JSON dict keyed by channel.
    reservation_timeout_per_channel = fields.Json(
        default=lambda self: {
            'voice': 30,
            'chat': 60,
            'sms': 300,
            'email': 86400,
        },
        help='Per-channel reservation timeout (seconds). The dispatcher '
             'reads this dict before the legacy scalar '
             '``reservation_timeout_seconds``.')
    inbound_address = fields.Char(
        help='Channel-specific identifier the queue listens on: SMS '
             'phone number, email address, or chat widget identifier. '
             'Webhook routing matches on this value.')

    # Stats compute from connect.task via task_ids.
    active_entry_count = fields.Integer('Active Callers', compute='_compute_queue_stats', readonly=True)
    avg_wait_time = fields.Integer('Avg Wait Time (s)', compute='_compute_queue_stats', readonly=True)

    # Round robin state
    last_agent_index = fields.Integer('Last Agent Index', default=0,
                                      help='Index of last agent tried in round robin')

    # `agent_queue_ids` (connect.agent.queue) is the single
    # source of truth for per-agent queue config.
    agent_queue_ids = fields.One2many(
        'connect.agent.queue', 'queue_id',
        string='Agent Queue Assignments',
        help='Per-agent queue assignment; the single source of truth for '
             'per-agent queue config.',
    )

    # The activity_reserved.timeout_seconds default in
    # data/activity_defaults.xml matches this scalar.
    reservation_timeout_seconds = fields.Integer(
        string='Reservation Timeout (seconds)',
        default=30,
        help='How long a Reserved offer sits with an agent before the '
             'dispatcher rescinds and rolls to the next eligible agent. '
             'The activity_reserved auto-transition timeout defaults to '
             'the same value for consistency.',
    )

    # Skip unavailable agents
    skip_unavailable = fields.Boolean(
        string='Skip Unavailable Agents',
        default=True,
        help='Skip agents who are on DND, offline, or already on a call. '
             'When enabled, only agents with presence status "available" '
             'and DND disabled will be called.',
    )

    # ondelete='set null' so a workflow can be deleted without cascading
    # queue removal; the queue falls back to global-only rule evaluation.
    workflow_id = fields.Many2one(
        'connect.workflow', ondelete='set null',
        help='Workflow whose rules + aging policy apply to tasks created '
             'on this queue. Global workflows still evaluate after this one.',
    )

    required_skill_ids = fields.One2many(
        'connect.queue.required.skill', 'queue_id',
        string='Required Skills',
        help='Queue-level skill requirements. Tasks created against this '
             'queue inherit these as their required_skill_ids; the dispatcher '
             'filters candidates by (skill_id, level_min) intersection.',
    )
    # ------------------------------------------------------------------
    # Unreachable-endpoint handling (F-02 / F-05). Three knobs, one story:
    # classify a dial leg that died instantly, stop re-offering that agent
    # for a while, and stop the hunt outright once it is clear nobody's
    # endpoint is answering.
    # ------------------------------------------------------------------
    unreachable_grace_seconds = fields.Integer(
        string='Unreachable Grace (seconds)',
        default=5,
        help='An agent dial leg that reaches a terminal carrier status '
             'within this many seconds of being offered is recorded as '
             '"Unreachable" rather than "Timed Out" — the endpoint never '
             'rang. 0 disables the split and records everything as Timed '
             'Out, which is the pre-1.10 behaviour.',
    )
    unreachable_cooldown_seconds = fields.Integer(
        string='Unreachable Cooldown (seconds)',
        default=60,
        help='After an "Unreachable" close the agent is skipped by the '
             'dispatcher for this long. Without it the dispatcher hands '
             'the task straight back to the endpoint that just failed, '
             'roughly once a second, and every retry is a real billable '
             'carrier dial. 0 disables the cooldown.',
    )
    max_unreachable_attempts = fields.Integer(
        string='Max Unreachable Attempts',
        default=3,
        help='Consecutive "Unreachable" offers after which the agent hunt '
             'is declared exhausted and the overflow action runs. This is '
             'what stops a caller being held for the full Max Wait Time '
             'when the cooldown above has emptied the candidate set. '
             '0 disables (the hunt then ends only on Max Dial Attempts or '
             'Max Wait Time).',
    )
    max_unreachable_hold_seconds = fields.Integer(
        string='Max Unreachable Hold (seconds)',
        default=90,
        help='Time-based twin of Max Unreachable Attempts. Once an '
             '"Unreachable" run starts (first unreachable close, stamped '
             'on task.unreachable_since) the hunt is declared exhausted '
             'this many seconds later, unless an offer that genuinely '
             'rang resets the run first. The attempt cap alone resolves '
             'in attempts x (cooldown + sweep pacing) — 2-4 minutes with '
             'the defaults — and production callers abandon around 2m30s, '
             'so the overflow treatment was often delivered to nobody. '
             '90s still allows a second dial after the default 60s '
             'cooldown while beating the observed abandonment point. '
             '0 disables the time cap.',
    )
    redispatch_backoff_seconds = fields.Integer(
        string='Redispatch Backoff (seconds)',
        default=2,
        help='Minimum gap between two dispatches of the same task when the '
             'candidate set has not changed. Re-offering an identical '
             'candidate set at wire speed is never right; the pending-task '
             'sweep retries once the gap has passed. 0 disables.',
    )
    zero_candidate_overflow_seconds = fields.Integer(
        string='Zero-Candidate Overflow (seconds)',
        default=120,
        help='A voice caller whose candidate set has been continuously '
             'empty for this long — nobody assigned, Ready, skilled and '
             'out of cooldown, and nobody even busy on a call — is routed '
             'to the overflow action instead of holding dead air until '
             'Max Wait Time. Emptiness caused by the capacity filter does '
             'NOT count: agents who are merely busy will come back, and '
             'that wait is governed by Max Wait Time. A never-offered '
             'task advances no attempt counter, so without this clock no '
             'counter-based hunt stop can ever fire for it. Keep this '
             'comfortably above Unreachable Cooldown so a set that is '
             'only cooling is rung again before the caller is given up '
             'on; the default is two pending-sweep cycles and double the '
             'default cooldown. 0 disables.',
    )
    auto_not_ready_consecutive_declines = fields.Integer(
        string='Auto-Not-Ready Threshold',
        default=3,
        help='Number of consecutive timeouts/declines/unreachable legs '
             'that trigger an auto-Not-Ready transition for the agent. '
             '0 disables. '
             'Real ACDs prevent "ghost ready" agents from staying in the '
             'pool indefinitely.',
    )

    # ------------------------------------------------------------------
    # EWT, SL, callback offer, whisper, schedule
    # ------------------------------------------------------------------
    ewt_seconds = fields.Integer(
        default=0, copy=False,
        help='Estimated wait time (seconds), computed from recent '
             'throughput by the EWT cron. See models/queue_ewt.py.')
    ewt_seconds_at = fields.Datetime(
        copy=False,
        help='When ewt_seconds was last computed. Reads compare against '
             'now() and ewt_stale_threshold_seconds for staleness.')
    ewt_default_seconds = fields.Integer(
        default=120,
        help='Fallback EWT used when the recent sample size is below '
             'the minimum sample size.')
    ewt_stale_threshold_seconds = fields.Integer(
        default=240,
        help='Reads of ewt_seconds_at older than this are flagged as '
             'stale. Default is 240s (4x the 60s cron cadence). At 90s the '
             'threshold was only 1.5x the cadence, so shared-worker jitter '
             '(inter-tick gaps of 100-150s on odoo.sh) fired false-positive '
             'staleness constantly. Real cron death is still caught at 4 '
             'missed minutes.')

    callback_offer_threshold_seconds = fields.Integer(
        default=120,
        help='Offer the caller a callback when EWT exceeds this. '
             'Wired by the offer_callback workflow rule effect; the IVR '
             'controller branches on task.callback_offer_eligible.')
    # S8 — supervisor monitor beep is jurisdictionally configurable. Some
    # regions (e.g. parts of EU) require an audible signal that a third
    # party is listening; default off matches US standard ACD behavior.
    supervisor_monitor_beep = fields.Boolean(
        default=False,
        help='Emit a beep when a supervisor joins this queue\'s tasks via '
             'the silent-monitor action. Required by some jurisdictions.')

    schedule_ids = fields.One2many(
        'connect.queue.schedule', 'queue_id',
        string='Open/Close Schedules',
        help='Active periods when this queue accepts new tasks. Empty = '
             'always open.')
    sl_target_ids = fields.One2many(
        'connect.sl.target', 'queue_id',
        string='Service Level Targets',
        help='SL attainment goals; the SL view + alert cron read these.')

    # ------------------------------------------------------------------
    # Supervisor dashboard counts (non-stored).
    # Reads are cheap; storing would force recomputes on every task /
    # agent / alert write, so all dashboard counts are computed on read
    # and intentionally left store=False.
    # ------------------------------------------------------------------
    dashboard_pending_count = fields.Integer(
        compute='_compute_dashboard_task_counts',
        help='Tasks in pending state on this queue (live).')
    dashboard_offered_count = fields.Integer(
        compute='_compute_dashboard_task_counts',
        help='Tasks currently offered to an agent (live).')
    dashboard_assigned_count = fields.Integer(
        compute='_compute_dashboard_task_counts',
        help='Tasks assigned/in-progress (live).')
    dashboard_abandoned_1h_count = fields.Integer(
        compute='_compute_dashboard_task_counts',
        help='Tasks abandoned in the last hour.')
    dashboard_agents_ready_count = fields.Integer(
        compute='_compute_dashboard_agent_counts',
        help='Agents on this queue currently in an Available activity.')
    dashboard_agents_busy_count = fields.Integer(
        compute='_compute_dashboard_agent_counts',
        help='Agents on this queue currently busy or in transitory ACW.')
    dashboard_agents_not_ready_count = fields.Integer(
        compute='_compute_dashboard_agent_counts',
        help='Agents on this queue currently unavailable / offline.')
    dashboard_alerts_open_count = fields.Integer(
        compute='_compute_dashboard_alerts_open_count',
        help='Open connect.sl.alert rows for this queue.')

    # ------------------------------------------------------------------
    # Supervisor dashboard traffic-light SL% + JSON time-series for
    # the dashboard_graph widget. Both fields are non-stored: read on
    # kanban render, never recomputed on task / agent / alert writes.
    # ------------------------------------------------------------------
    kanban_dashboard_graph = fields.Text(
        compute='_compute_kanban_dashboard_graph',
        help='JSON time-series for the supervisor dashboard mini-graph. '
             'Returns a structure compatible with the core dashboard_graph '
             'widget (see /mnt/odoo/19.0/odoo/addons/account/models/'
             'account_journal_dashboard.py:get_bar_graph_datas / '
             'register at /mnt/odoo/19.0/odoo/addons/web/static/src/views/'
             'fields/journal_dashboard_graph/journal_dashboard_graph_field.'
             'js:180). Time window: last 1h of task arrivals bucketed per '
             '5min (12 buckets).')
    dashboard_sl_health = fields.Selection([
        ('unknown', 'Unknown'),
        ('ok', 'OK'),
        ('warning', 'Warning'),
        ('critical', 'Critical'),
    ], compute='_compute_dashboard_sl_health',
       help='Rolling SL classification for the dashboard traffic light. '
            'Read from connect.sl.attainment for the current bucket; '
            'compares to the queue\'s sl_target_ids alert_pct/target_pct.')
    dashboard_sl_attainment_pct = fields.Float(
        compute='_compute_dashboard_sl_health',
        help='Rolling SL %, sibling of dashboard_sl_health for display.')

    def is_open(self, when=None):
        """Return True when the queue should accept new tasks at `when`.

        Returns True when:
          - No schedule rows are attached (always-open).
          - Any active schedule period matches the timestamp.

        Closed queues refuse dispatch in :meth:`connect.dispatcher.dispatch_task`
        (the task is created but never offered; the IVR plays a closed
        message).

        Fail-open: if a schedule period cannot be evaluated (e.g. an
        out-of-band invalid timezone), that schedule is skipped with an
        ERROR rather than silently shifting the window to UTC. When that
        leaves no evaluable period the queue is treated as OPEN — never
        block live traffic on a config error.
        """
        self.ensure_one()
        active = self.schedule_ids.filtered('active')
        if not active:
            return True
        if when is None:
            when = fields.Datetime.now()
        evaluable = False
        for schedule in active:
            for period in schedule.period_ids:
                try:
                    matched = period.matches(when)
                except Exception:
                    logger.error(
                        '[schedule] event=is_open_period_skipped queue_id=%s '
                        'schedule_id=%s reason=uneval_fail_open',
                        self.id, schedule.id)
                    continue
                evaluable = True
                if matched:
                    return True
        # No period matched. Open only if NOTHING was evaluable (config
        # error → fail open); otherwise genuinely closed.
        return not evaluable

    is_open_now = fields.Boolean(
        compute='_compute_is_open_now',
        help='Live open/closed state per the attached schedules. Surfaces '
             'a schedule-driven closure on the queue form so a silent gate '
             '(the IVR playing the closed message) is visible to admins.')
    closed_by_schedule_name = fields.Char(
        compute='_compute_is_open_now',
        help='Name of the schedule currently keeping this queue closed '
             '(blank when open or no schedule applies).')

    @api.depends('schedule_ids', 'schedule_ids.active',
                 'schedule_ids.period_ids')
    def _compute_is_open_now(self):
        for rec in self:
            try:
                rec.is_open_now = rec.is_open()
            except Exception:
                rec.is_open_now = True
            active = rec.schedule_ids.filtered('active')
            rec.closed_by_schedule_name = (
                active[:1].sudo().name
                if (active and not rec.is_open_now) else False)

    @api.model_create_multi
    def create(self, vals_list):
        """Auto-seed a default workflow for any new queue without
        `workflow_id` set.

        Without this hook a new queue ends up with workflow_id=NULL and
        only the global defaults workflow's aging applies — and that
        workflow ships with aging_enabled=False. Task starvation
        prevention silently regresses for every new queue.

        When an email queue is created with ``inbound_address`` set, log
        a structured INFO so the operator knows to wire the mail.alias
        themselves; the custom mail.thread-inheriting bridge model is
        per-deployment, so the framework cannot auto-create a model-bound
        alias.
        """
        queues = super().create(vals_list)
        from .workflow import seed_default_workflow_for_queue
        for queue in queues:
            try:
                seed_default_workflow_for_queue(self.env, queue)
            except Exception:
                logger.exception(
                    '[phase3] event=queue_default_workflow_seed_failed '
                    'queue_id=%s', queue.id)
            # Surface the alias requirement at create time. The actual
            # mail.alias is operator-created and bound to the deployment's
            # bridge model (helpdesk.ticket / crm.lead / custom).
            # Auto-binding here would require the operator to pre-declare
            # the bridge model on the queue.
            if (queue.task_channel == 'email'
                    and queue.inbound_address):
                logger.info(
                    '[queue] event=email_queue_alias_required '
                    'queue_id=%s inbound_address=%s '
                    'note=create_mail_alias_pointing_to_deployment_model',
                    queue.id, queue.inbound_address)
        return queues

    def write(self, vals):
        """Mirror the create-time INFO when an existing queue is
        reconfigured to email + inbound_address."""
        res = super().write(vals)
        if 'inbound_address' in vals or 'task_channel' in vals:
            for queue in self:
                if (queue.task_channel == 'email'
                        and queue.inbound_address):
                    logger.info(
                        '[queue] event=email_queue_alias_required '
                        'queue_id=%s inbound_address=%s '
                        'note=create_mail_alias_pointing_to_deployment_model',
                        queue.id, queue.inbound_address)
        return res

    # ------------------------------------------------------------------
    # Supervisor dashboard live refresh via bus
    # ------------------------------------------------------------------
    # Single channel + single notification type. Empty payload — clients
    # refresh the whole kanban which is fine for the ≤30-queue cardinality
    # of any real deployment. Sharding-by-queue would only matter at
    # hundreds of queues; not worth the complexity.
    _DASHBOARD_BUS_CHANNEL = 'connect.queue_dashboard'
    _DASHBOARD_BUS_TYPE = 'queue_dashboard_changed'
    # Precommit data key — dedup flag for the "send one notification per
    # transaction" pattern. Idiom: precedent in
    # /mnt/odoo/19.0/odoo/addons/mail/models/mail_thread.py:533-555 where
    # _track_finalize is registered exactly once per transaction via a
    # data-key guard, and aggregated state lives in cr.precommit.data.
    _DASHBOARD_PRECOMMIT_KEY = 'connect.queue_dashboard.pending'

    @api.model
    def _notify_dashboard_changed(self):
        """Emit a deferred bus event so subscribed kanban views refresh.

        Multiple writes inside a single transaction collapse to ONE bus
        event. The actual bus.bus._sendone call is enqueued via
        cr.precommit.add — this guarantees the notification fires AFTER
        the data is visible to other transactions (postgres NOTIFY is
        only delivered at commit time, see
        /mnt/odoo/19.0/odoo/addons/bus/models/bus.py:138-167).

        Fire-and-forget: if the bus runtime is unavailable or the schema
        hasn't been migrated yet, swallow the exception. The dashboard
        still renders correctly on page reload — live refresh is an
        enhancement, not a correctness requirement.
        """
        cr = self.env.cr
        if cr.precommit.data.get(self._DASHBOARD_PRECOMMIT_KEY):
            # Already enqueued for this transaction; collapse.
            return
        cr.precommit.data[self._DASHBOARD_PRECOMMIT_KEY] = True
        env = self.env

        @cr.precommit.add
        def _emit_dashboard_bus():
            # Pop the flag so the next transaction on this cursor starts
            # fresh. Safe: precommit.run() clears data after callbacks
            # anyway, but explicit pop documents the contract.
            env.cr.precommit.data.pop(
                Queue._DASHBOARD_PRECOMMIT_KEY, None)
            try:
                env['bus.bus']._sendone(
                    Queue._DASHBOARD_BUS_CHANNEL,
                    Queue._DASHBOARD_BUS_TYPE,
                    {})
            except Exception:
                logger.exception(
                    '[dashboard] event=bus_emit_failed '
                    'channel=%s type=%s',
                    Queue._DASHBOARD_BUS_CHANNEL,
                    Queue._DASHBOARD_BUS_TYPE)

    def _compute_queue_stats(self):
        """Compute active caller count and average wait time.

        Sources from connect.task. Search-based to avoid adding a
        reverse-relation field.
        """
        Task = self.env['connect.task'].sudo()
        for queue in self:
            queue.active_entry_count = Task.search_count([
                ('queue_id', '=', queue.id),
                ('state', 'in', ('pending', 'offered')),
            ])
            recent_assigned = Task.search([
                ('queue_id', '=', queue.id),
                ('state', '=', 'assigned'),
                ('assigned_at', '!=', False),
                ('entered_at', '!=', False),
            ], order='assigned_at desc', limit=50)
            if recent_assigned:
                total = sum(
                    int((t.assigned_at - t.entered_at).total_seconds())
                    for t in recent_assigned
                )
                queue.avg_wait_time = total // len(recent_assigned)
            else:
                queue.avg_wait_time = 0

    # ------------------------------------------------------------------
    # Supervisor dashboard computes.
    # Each compute issues O(1) grouped reads scaled by category, never
    # by record count. Non-stored: a per-task or per-agent write must
    # not trigger a recompute storm.
    # ------------------------------------------------------------------
    def _compute_dashboard_task_counts(self):
        Task = self.env['connect.task'].sudo()
        if not self:
            return
        # Live state buckets: pending / offered / assigned in one read.
        state_rows = Task._read_group(
            domain=[('queue_id', 'in', self.ids),
                    ('state', 'in', ('pending', 'offered', 'assigned'))],
            groupby=['queue_id', 'state'],
            aggregates=['__count'],
        )
        by_queue = {qid: {'pending': 0, 'offered': 0, 'assigned': 0}
                    for qid in self.ids}
        for queue, state, count in state_rows:
            if queue.id in by_queue and state in by_queue[queue.id]:
                by_queue[queue.id][state] = count
        # Abandoned-in-last-hour is a separate domain; the rolling
        # window changes every read so it cannot share the bucket above.
        one_hour_ago = fields.Datetime.now() - timedelta(hours=1)
        aban_rows = Task._read_group(
            domain=[('queue_id', 'in', self.ids),
                    ('state', '=', 'abandoned'),
                    ('abandoned_at', '>=', one_hour_ago)],
            groupby=['queue_id'],
            aggregates=['__count'],
        )
        aban_by_q = {queue.id: count for queue, count in aban_rows}
        for q in self:
            bucket = by_queue.get(q.id, {})
            q.dashboard_pending_count = bucket.get('pending', 0)
            q.dashboard_offered_count = bucket.get('offered', 0)
            q.dashboard_assigned_count = bucket.get('assigned', 0)
            q.dashboard_abandoned_1h_count = aban_by_q.get(q.id, 0)

    def _compute_dashboard_agent_counts(self):
        """Agent presence rolled up per (queue, activity category).

        Maps connect.agent.activity.category -> dashboard bucket:
            available             -> ready
            busy, transitory      -> busy (transitory == Reserved/Ringing
                                           and ACW; supervisors read this
                                           as "currently engaged")
            unavailable, offline  -> not_ready
        """
        AgentQueue = self.env['connect.agent.queue'].sudo()
        if not self:
            return
        # Group across the join: agent_queue -> agent.activity_id.category.
        # Odoo's _read_group walks the relation; the returned groupby
        # value is the selection string (or False).
        rows = AgentQueue._read_group(
            domain=[('queue_id', 'in', self.ids),
                    ('enabled', '=', True)],
            groupby=['queue_id', 'agent_id.activity_id.category'],
            aggregates=['__count'],
        )
        ready_map = {qid: 0 for qid in self.ids}
        busy_map = {qid: 0 for qid in self.ids}
        not_ready_map = {qid: 0 for qid in self.ids}
        for queue, category, count in rows:
            qid = queue.id
            if qid not in ready_map:
                continue
            if category == 'available':
                ready_map[qid] += count
            elif category in ('busy', 'transitory'):
                busy_map[qid] += count
            elif category in ('unavailable', 'offline'):
                not_ready_map[qid] += count
            # Unknown / False category falls through silently — the
            # category constraint on connect.agent.activity guarantees
            # only the values above can land here.
        for q in self:
            q.dashboard_agents_ready_count = ready_map.get(q.id, 0)
            q.dashboard_agents_busy_count = busy_map.get(q.id, 0)
            q.dashboard_agents_not_ready_count = not_ready_map.get(q.id, 0)

    def _compute_dashboard_alerts_open_count(self):
        Alert = self.env['connect.sl.alert'].sudo()
        if not self:
            return
        rows = Alert._read_group(
            domain=[('queue_id', 'in', self.ids),
                    ('state', '=', 'open')],
            groupby=['queue_id'],
            aggregates=['__count'],
        )
        by_q = {queue.id: count for queue, count in rows}
        for q in self:
            q.dashboard_alerts_open_count = by_q.get(q.id, 0)

    # ------------------------------------------------------------------
    # Dashboard graph + SL traffic light.
    # ------------------------------------------------------------------
    # Window: 12 buckets of 5 minutes = trailing 60 minutes. Bar height
    # is total task arrivals (entered_at) in the bucket; bar color
    # ('past'/'future') encodes whether the bucket is "mostly closed"
    # (every ended state dominant) vs "mostly live" (pending+offered+
    # assigned dominant). The bar widget treats 'past' / 'future' as
    # distinct color slots — see
    # /mnt/odoo/19.0/odoo/addons/web/static/src/views/fields/
    # journal_dashboard_graph/journal_dashboard_graph_field.js:111-121.
    _DASHBOARD_GRAPH_WINDOW_MINUTES = 60
    _DASHBOARD_GRAPH_BUCKET_MINUTES = 5

    # Time-windowed compute — value is "tasks in the last N minutes"
    # so there is no field-level dependency we can declare. depends_context
    # marks it as context-dependent (Odoo invalidates the cache per
    # request boundary), and the bus refresh (queue_dashboard_kanban.js)
    # re-loads the kanban which retriggers this read. Without any
    # @api.depends* decorator Odoo 19 emits a warning at registry load
    # and may skip cache invalidation.
    @api.depends_context('uid')
    def _compute_kanban_dashboard_graph(self):
        if not self:
            return
        Task = self.env['connect.task'].sudo()
        bucket_minutes = self._DASHBOARD_GRAPH_BUCKET_MINUTES
        window_minutes = self._DASHBOARD_GRAPH_WINDOW_MINUTES
        n_buckets = window_minutes // bucket_minutes
        now = fields.Datetime.now()
        # Snap the latest edge to the start of the current 5-min bucket
        # so labels align ("HH:MM"). Floor seconds + sub-bucket minutes.
        floored = now.replace(second=0, microsecond=0)
        floored = floored - timedelta(
            minutes=floored.minute % bucket_minutes)
        # Build bucket boundaries: [b0, b1, b2, ..., b12], where bN is
        # the right edge of bucket N (exclusive) and b0 is the left edge
        # of the oldest bucket (inclusive).
        edges = [floored - timedelta(minutes=(n_buckets - i) * bucket_minutes)
                 for i in range(n_buckets + 1)]
        window_start = edges[0]
        # Single grouped read across all queues by task state, filtered
        # to entries in the window. We bucket in Python — Postgres would
        # require a generate_series CTE or a width_bucket call which is
        # not worth the complexity at <=N*12*states cardinality.
        rows = Task._read_group(
            domain=[('queue_id', 'in', self.ids),
                    ('entered_at', '>=', window_start),
                    ('entered_at', '<', floored)],
            groupby=['queue_id', 'state'],
            aggregates=['__count', 'entered_at:array_agg'],
        )
        # rows: [(queue_record, state_str, count, [entered_at, ...]), ...]
        # Task lifecycle states (see task.py).
        live_states = ('pending', 'offered', 'assigned')
        closed_states = ('completed', 'abandoned', 'timed_out', 'failed')
        per_queue = {qid: [{'live': 0, 'closed': 0}
                           for _i in range(n_buckets)]
                     for qid in self.ids}
        for queue_rec, state, _count, dts in rows:
            if state in live_states:
                kind = 'live'
            elif state in closed_states:
                kind = 'closed'
            else:
                continue
            qid = queue_rec.id
            slots = per_queue.get(qid)
            if slots is None:
                continue
            for dt in dts or ():
                # Find bucket via integer division on minute-offset.
                delta_min = int((dt - window_start).total_seconds() // 60)
                idx = delta_min // bucket_minutes
                if 0 <= idx < n_buckets:
                    slots[idx][kind] += 1
        for q in self:
            slots = per_queue.get(q.id, [])
            data_points = []
            for i in range(n_buckets):
                bucket = slots[i] if i < len(slots) else {'live': 0,
                                                          'closed': 0}
                live = bucket['live']
                closed = bucket['closed']
                value = live + closed
                # Color slot: live-dominant bars use 'future' (the
                # secondary color in the widget — typically lighter,
                # connoting in-progress); closed-dominant bars use
                # 'past' (the primary, darker color). Empty buckets
                # default to 'past' so the axis stays consistent with
                # the account-journal precedent.
                if value == 0:
                    point_type = 'past'
                elif live > closed:
                    point_type = 'future'
                else:
                    point_type = 'past'
                # Label: HH:MM at the LEFT edge of the bucket.
                label = edges[i].strftime('%H:%M')
                data_points.append({
                    'label': label,
                    'value': value,
                    'type': point_type,
                })
            graph_key = _('Tasks (last %dm)') % window_minutes
            payload = [{
                'values': data_points,
                'title': q.name or '',
                'key': graph_key,
                'is_sample_data': False,
            }]
            q.kanban_dashboard_graph = json.dumps(payload)

    @api.depends('sl_target_ids.target_pct', 'sl_target_ids.alert_pct')
    @api.depends_context('uid')
    def _compute_dashboard_sl_health(self):
        """Roll the most recent connect.sl.attainment bucket forward into
        a traffic-light selection + display percentage.

        Classification:
            no sl_target_ids configured  -> 'unknown', pct = 0.0
            no attainment rows in window -> 'unknown', pct = 0.0
            attainment_pct >= target_pct -> 'ok'
            attainment_pct >= alert_pct  -> 'warning'
            else                         -> 'critical'

        The attainment view is hourly-bucketed; we read the latest
        bucket per queue and average across any per-channel target rows
        that contributed (typical: one row).
        """
        if not self:
            return
        Attainment = self.env['connect.sl.attainment'].sudo()
        # Latest hourly bucket — DATE_TRUNC('hour', NOW()) in Postgres
        # terms. We approximate in Python: the current hour boundary.
        now = fields.Datetime.now()
        current_bucket_start = now.replace(
            minute=0, second=0, microsecond=0)
        rows = Attainment._read_group(
            domain=[('queue_id', 'in', self.ids),
                    ('bucket', '>=', current_bucket_start)],
            groupby=['queue_id'],
            aggregates=['attainment_pct:avg'],
        )
        attain_by_q = {queue.id: pct or 0.0 for queue, pct in rows}
        for q in self:
            targets = q.sl_target_ids
            if not targets:
                q.dashboard_sl_health = 'unknown'
                q.dashboard_sl_attainment_pct = 0.0
                continue
            tgt = targets[0]
            attainment = attain_by_q.get(q.id)
            if attainment is None:
                q.dashboard_sl_health = 'unknown'
                q.dashboard_sl_attainment_pct = 0.0
                continue
            q.dashboard_sl_attainment_pct = attainment
            if attainment >= tgt.target_pct:
                q.dashboard_sl_health = 'ok'
            elif attainment >= tgt.alert_pct:
                q.dashboard_sl_health = 'warning'
            else:
                q.dashboard_sl_health = 'critical'

    # ------------------------------------------------------------------
    # Drill-down actions wired to kanban cards.
    # Each returns an ir.actions.act_window scoped to the current queue.
    # ------------------------------------------------------------------
    def action_dashboard_view_pending_tasks(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Pending Tasks — %s') % self.name,
            'res_model': 'connect.task',
            'view_mode': 'list,form',
            'domain': [('queue_id', '=', self.id), ('state', '=', 'pending')],
            'context': {'search_default_queue_id': self.id},
        }

    def action_dashboard_view_offered_tasks(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Offered Tasks — %s') % self.name,
            'res_model': 'connect.task',
            'view_mode': 'list,form',
            'domain': [('queue_id', '=', self.id), ('state', '=', 'offered')],
            'context': {'search_default_queue_id': self.id},
        }

    def action_dashboard_view_assigned_tasks(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Assigned Tasks — %s') % self.name,
            'res_model': 'connect.task',
            'view_mode': 'list,form',
            'domain': [('queue_id', '=', self.id), ('state', '=', 'assigned')],
            'context': {'search_default_queue_id': self.id},
        }

    def action_dashboard_view_open_alerts(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Open SL Alerts — %s') % self.name,
            'res_model': 'connect.sl.alert',
            'view_mode': 'list,form',
            'domain': [('queue_id', '=', self.id), ('state', '=', 'open')],
            'context': {'search_default_queue_id': self.id},
        }

    def action_view_active_entries(self):
        """Open the active (pending/offered) tasks for this queue.

        Active callers live on connect.task. Domain mirrors
        active_entry_count in _compute_queue_stats so the stat button and
        the list it opens agree.
        """
        self.ensure_one()
        action = self.env.ref('connect.task_action').read()[0]
        action['domain'] = [
            ('queue_id', '=', self.id),
            ('state', 'in', ('pending', 'offered')),
        ]
        action['context'] = {
            'search_default_queue_id': self.id,
            'default_queue_id': self.id,
        }
        return action

    # ========== Background Job Processing Methods ==========

    def process_queue_entry(self, entry_id):
        """DEPRECATED — dispatch is now task-driven (connect.task /
        connect.dispatcher). This method is retained as an inert stub so
        any stale queue_job entries in the runner queue no-op gracefully
        instead of resurrecting the legacy polling loop.

        The legacy strategy implementations and `_schedule_retry` were
        deleted; the dispatcher's task-push (in connect.task.create) and
        agent-pull (in agent._apply_transition postcommit) now drive
        every offer.
        """
        self.ensure_one()
        logger.info(
            '[dispatcher] event=legacy_polling_noop entry_id=%s queue_id=%s '
            'reason=phase2_dispatch_in_use',
            entry_id, self.id)
        return False

    # ========== Queue Strategy Implementations ==========

    def _get_available_agents(self):
        """Filter agents to only those currently available.

        The canonical availability signal is
        ``connect.agent.activity_id.can_be_assigned``; the legacy
        ``presence_status`` / ``dnd_enabled`` columns on connect.user
        were removed. Returns connect.user (preserves the legacy shape).
        """
        enabled = self.agent_queue_ids.filtered(lambda a: a.enabled)
        if not self.skip_unavailable:
            return enabled.mapped('agent_id.connect_user_id')
        ready_agents = enabled.mapped('agent_id').filtered(
            lambda a: a.activity_id and a.activity_id.can_be_assigned)
        return ready_agents.mapped('connect_user_id')

    # NOTE: legacy _strategy_ring_all / _strategy_round_robin /
    # _strategy_longest_idle / _strategy_weighted methods were removed.
    # dispatcher._rank_candidates (in models/dispatcher.py) is the
    # canonical implementation; queue.strategy remains a configuration
    # field that the dispatcher reads.

    # ========== Direct Connect Callback Methods ==========

    def check_and_call_pending_callbacks(self):
        """Check for pending direct-connect callbacks and initiate them.

        Task-driven callbacks are dispatched through ``connect.dispatcher``;
        this method is retained as a no-op for cron contract stability.
        """
        self.ensure_one()
        return False

    @api.model
    def process_pending_callbacks(self):
        """Cron entry point: fire direct-connect callbacks on all queues."""
        queues = self.sudo().search([])
        for queue in queues:
            try:
                queue.check_and_call_pending_callbacks()
            except Exception:
                logger.exception(f'process_pending_callbacks failed for queue {queue.id}')

    # ------------------------------------------------------------------
    # Carrier-neutral admission and prompts
    # ------------------------------------------------------------------

    def _admit_inbound_task(self, leg_ref, caller_number=None, from_uri=None,
                            provider=None, entering=False):
        """Idempotently resolve (or create) the task for an inbound voice
        caller on leg `leg_ref` of `provider`, and establish its room name.

        Returns the task, or an empty recordset when there is no live leg:
        an extension preview, a click-to-call dry run or a health probe has
        no leg, and a task created for it could never be matched by a
        webhook and abandoned, so it would age to the front of the queue
        and absorb offers no agent can answer.

        A caller the queue has overflowed keeps their task while they still
        ask how to hold: queueing them again would ring agents for someone
        who is leaving a message. One who is `entering` the queue anew on the
        same leg gets a new task.

        The room name is set BEFORE any agent is offered the call, so the
        caller and every agent leg meet in the same room.
        """
        self.ensure_one()
        Task = self.env['connect.task'].sudo()
        if not leg_ref:
            logger.info(
                '[dispatcher] event=task_create_skipped queue_id=%s '
                'reason=no_call_sid', self.id)
            return self.env['connect.task']
        task = Task.search([
            ('caller_sid', '=', leg_ref),
            ('queue_id', '=', self.id),
            ('state', 'in', ('pending', 'offered', 'assigned')),
        ], limit=1)
        if not task and not entering:
            task = Task.search([
                ('caller_sid', '=', leg_ref),
                ('queue_id', '=', self.id),
                ('state', '=', 'timed_out'),
            ], order='id desc', limit=1)
        tool = self.env['connect.tool'].sudo().search(
            [('adapter', '=', provider)], limit=1) if provider else None
        if provider and not tool:
            logger.warning(
                '[dispatcher] event=carrier_tool_missing queue_id=%s '
                'provider=%s', self.id, provider)
        if not task:
            task_required = [
                (0, 0, {
                    'skill_id': req.skill_id.id,
                    'level_min': req.level_min,
                })
                for req in self.required_skill_ids
            ]
            task = Task.create({
                'queue_id': self.id,
                'caller_sid': leg_ref,
                'caller_number': caller_number,
                'caller_from_uri': from_uri,
                'state': 'pending',
                'required_skill_ids': task_required,
                # Creating the task offers it, and the offer asks the
                # task's carrier to ring the agents.
                'tool_id': tool.id if tool else False,
            })
            logger.info(
                '[dispatcher] event=task_created task_id=%s queue_id=%s',
                task.id, self.id)
        if tool and not task.tool_id:
            task.tool_id = tool
        task._ensure_conference_name()
        return task

    @api.private
    def admit(self, provider, event):
        """Admit the inbound caller of `event` on `provider` and return the
        program that parks the caller in the task's room.

        A carrier's number or extension routed to this queue reaches it
        through `connect.queue.routable._route_to_queue`, and the carrier's
        own queue entry point calls it directly.
        """
        self.ensure_one()
        # A carrier that cannot hold the caller in a room or ring an agent
        # into it is refused here, before a task exists that no agent could
        # ever be offered.
        Carrier = self.env['connect.carrier']
        Carrier.carrier_require('park', provider)
        Carrier.carrier_require('offer_leg', provider)
        queue = self.sudo()
        task = queue._admit_inbound_task(
            event.leg_ref, event.caller, event.caller, provider=provider,
            entering=True)
        if not task:
            return tuple(p for p in (
                queue._queue_prompt('please_hold'), neutral.Pause(5)) if p)
        program = [queue._queue_prompt('greeting', {'task': task})]
        program.append(neutral.Park(
            room=task._ensure_conference_name(),
            wait_event='hold:%d' % queue.id))
        return tuple(p for p in program if p)

    def _prompt_audio(self, field_name, seed=None):
        """The recording the queue plays for a prompt, or None to speak it.

        `field_name` names the queue's own prompt setting and `seed` the
        shipped default. Without an audio library there are neither, and
        every prompt is spoken; connect_pbx supplies both.
        """
        return None

    def _queue_prompt(self, kind, ctx=None):
        """The verb that speaks prompt `kind` (a QUEUE_PROMPTS key)."""
        ctx = ctx or {}
        text = QUEUE_PROMPTS.get(kind)
        if text is None:
            return None
        return neutral.Say(text.format(**{
            key: value for key, value in ctx.items() if key != 'task'}))

