# -*- coding: utf-8 -*-

import json
import logging
import requests
from datetime import timedelta
from urllib.parse import urljoin
from odoo import fields, models, api, release, _
from odoo.exceptions import ValidationError
from odoo.addons.connect_pbx.models.audio_referrer_mixin import (
    SELECTABLE_AUDIO_STATES,
    URL_PLAYABLE_AUDIO_SOURCES,
)
from odoo.addons.connect_twilio.models.twiml import pretty_xml
from odoo.addons.connect.models.settings import debug
from odoo.addons.connect_pbx.tools import reraise_if_concurrency_retry

# Single advisory-lock namespace across bridge, agent transitions, and
# dispatcher. ASCII 'CENQ'. Importing the source of truth from agent.py
# prevents drift; tests that import AGENT_LOCK_NAMESPACE from here
# keep working via the alias below.
from .agent import LOCK_NS as AGENT_LOCK_NAMESPACE  # noqa: F401
from .log_utils import sanitize_payload

logger = logging.getLogger(__name__)

DEFAULT_WAIT_MUSIC = 'https://com.twilio.music.classical.s3.amazonaws.com/BusyStrings.mp3'
DEFAULT_OVERFLOW_MESSAGE = (
    'We apologize, but all agents are currently unavailable. '
    'Please try again later.'
)


class Queue(models.Model):
    _name = 'connect.queue'
    _description = 'Queue'

    sid = fields.Char('SID', readonly=True)
    name = fields.Char(required=True, help='Display name for this queue')
    wait_app = fields.Many2one('connect.twilio.twiml', string='Client Wait App', ondelete='restrict',
                               help='TwiML app played to the caller while waiting in queue')
    wait_url = fields.Char(compute='_get_urls')
    connect_app = fields.Many2one('connect.twilio.twiml', string='Agent Connect App', ondelete='restrict',
                                  help='TwiML app executed when an agent connects to the caller')
    disconnect_app = fields.Many2one('connect.twilio.twiml', string='Client Disconnect App', ondelete='restrict',
                                     help='TwiML app executed when the caller leaves the queue')
    record_calls = fields.Boolean(help='If enabled, calls answered from this queue will be recorded')
    wait_music_audio_id = fields.Many2one(
        'connect.audio',
        string='Wait Music',
        ondelete='set null',
        domain=[
            ('state', 'in', SELECTABLE_AUDIO_STATES),
            ('source', 'in', URL_PLAYABLE_AUDIO_SOURCES),
        ],
        help='Audio asset looped while the caller waits. Leave empty for '
             'default Twilio hold music.',
    )
    exten = fields.Many2one('connect.twilio.exten', ondelete='set null', readonly=True)
    exten_number = fields.Char(related='exten.number')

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
    overflow_audio_id = fields.Many2one(
        'connect.audio',
        string='Overflow Message',
        ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Audio played to the caller when max wait time is exceeded.')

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

    # Caller-facing audio prompts (sourced via connect.audio for tokenized rendering)
    welcome_back_audio_id = fields.Many2one(
        'connect.audio', string='Welcome-Back Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played when a returning callback caller is bridged back to the queue.')
    pin_invalid_audio_id = fields.Many2one(
        'connect.audio', string='PIN Invalid Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played when an entered PIN does not match any callback request.')
    pin_expired_audio_id = fields.Many2one(
        'connect.audio', string='PIN Expired Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played when an entered PIN matches but is past its TTL.')
    rejoin_offer_audio_id = fields.Many2one(
        'connect.audio', string='Rejoin Offer Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played after invalid/expired PIN to offer rejoining the main queue.')
    bridge_hold_audio_id = fields.Many2one(
        'connect.audio', string='Bridge Hold Music', ondelete='set null',
        domain=[
            ('state', 'in', SELECTABLE_AUDIO_STATES),
            ('source', 'in', URL_PLAYABLE_AUDIO_SOURCES),
        ],
        help='Audio looped while the returning caller waits in the bridge conference.')
    pin_delivery_voice_audio_id = fields.Many2one(
        'connect.audio', string='PIN Delivery (voice)', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Spoken to the caller when delivering a PIN via voice. '
             'Tokens: {pin_spoken}, {callback_pin_ttl_minutes}.')
    pin_delivery_sms_audio_id = fields.Many2one(
        'connect.audio', string='PIN Delivery (SMS)', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Body sent to the caller as SMS when delivering a PIN. '
             'Tokens: {callback_pin}, {callback_pin_ttl_minutes}.')

    # ------------------------------------------------------------------
    # Caller prompts (operator-managed connect.audio). Each field is NULL by
    # default; the code falls back to the seeded global record (env.ref) when
    # NULL and to a hard-coded literal say when even that fails — so a missing
    # or mis-rendered audio NEVER drops the prompt. See data/audio_phase6.xml.
    # ------------------------------------------------------------------
    greeting_audio_id = fields.Many2one(
        'connect.audio', string='Entry Greeting', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='One-time greeting played to the caller on entry, BEFORE they '
             'join the hold conference. NULL falls back to the seeded '
             'connect_enqueue.audio_queue_greeting, then to a literal.')
    position_audio_id = fields.Many2one(
        'connect.audio', string='Position Announcement', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Repeating "You are number N in the queue." line played in the '
             'hold loop for position > 1. The synthetic {position} token is '
             'substituted in code (str.format), so this audio is NOT '
             'is_dynamic. Position 1 ("You are next in line.") stays a code '
             'literal. NULL falls back to the seeded '
             'connect_enqueue.audio_queue_position, then to a literal.')
    overflow_callback_audio_id = fields.Many2one(
        'connect.audio', string='Overflow Callback Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played on the callback overflow action, after overflow_audio_id, '
             'just before hangup ("You will receive a callback ... Goodbye."). '
             'NULL falls back to seeded connect_enqueue.audio_overflow_callback.')
    callback_pin_saved_audio_id = fields.Many2one(
        'connect.audio', string='Callback Saved (PIN rejoin)',
        ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Confirmation played when a PIN-rejoin callback is saved. NULL '
             'falls back to seeded connect_enqueue.audio_callback_pin_saved.')
    callback_saved_audio_id = fields.Many2one(
        'connect.audio', string='Callback Saved (direct connect)',
        ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Confirmation played when a direct-connect callback is saved. '
             'NULL falls back to seeded connect_enqueue.audio_callback_saved.')
    pin_entry_prompt_audio_id = fields.Many2one(
        'connect.audio', string='PIN Entry Prompt', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Played in the PIN-gather prompt ("Please enter your six digit '
             'P. I. N."). NULL falls back to seeded '
             'connect_enqueue.audio_pin_entry_prompt.')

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
             'this; voice tasks rely on Twilio call-end events. Prefer '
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
             '24h; chat 10m; sms 30m; voice 0 (uses Twilio call-end). '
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
        help='An agent dial leg that reaches a terminal Twilio status '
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
             'Twilio dial. 0 disables the cooldown.',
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
    callback_offer_audio_id = fields.Many2one(
        'connect.audio', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='IVR audio prompt offering the callback option.')

    whisper_audio_id = fields.Many2one(
        'connect.audio', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        help='Audio played to the agent BEFORE the caller is connected. '
             'Tokens: {queue_name}, {caller_name}, {caller_number_spoken}, '
             '{priority}.')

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
    _DASHBOARD_BUS_CHANNEL = 'connect_enqueue.queue_dashboard'
    _DASHBOARD_BUS_TYPE = 'queue_dashboard_changed'
    # Precommit data key — dedup flag for the "send one notification per
    # transaction" pattern. Idiom: precedent in
    # /mnt/odoo/19.0/odoo/addons/mail/models/mail_thread.py:533-555 where
    # _track_finalize is registered exactly once per transaction via a
    # data-key guard, and aggregated state lives in cr.precommit.data.
    _DASHBOARD_PRECOMMIT_KEY = 'connect_enqueue.queue_dashboard.pending'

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
    # (completed+abandoned dominant) vs "mostly live" (pending+offered+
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
        closed_states = ('completed', 'abandoned')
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

    def _get_urls(self):
        api_url = self.env['connect.settings'].get_param('api_url')
        for rec in self:
            rec.wait_url = urljoin(api_url, 'twilio/webhook/queue/{}/render_wait_app'.format(rec.id))

    @api.model
    def _bridge_url(self, suffix):
        """Build an absolute Twilio webhook URL on the bridge surface.

        Centralised so the conference TwiML, the caller-leg statusCallback,
        and the AMD/outbound-status callbacks all stay in sync with the
        controller routes registered in controllers/webhooks.py.
        """
        api_url = self.env['connect.settings'].sudo().get_param('api_url') or ''
        return urljoin(api_url, 'twilio/webhook/queue/' + suffix.lstrip('/'))

    def create_extension(self):
        self.ensure_one()
        return self.env['connect.twilio.exten'].create_extension(self, 'queue')

    def action_view_active_entries(self):
        """Open the active (pending/offered) tasks for this queue.

        Active callers live on connect.task. Domain mirrors
        active_entry_count in _compute_queue_stats so the stat button and
        the list it opens agree.
        """
        self.ensure_one()
        action = self.env.ref('connect_enqueue.task_action').read()[0]
        action['domain'] = [
            ('queue_id', '=', self.id),
            ('state', 'in', ('pending', 'offered')),
        ]
        action['context'] = {
            'search_default_queue_id': self.id,
            'default_queue_id': self.id,
        }
        return action

    @api.model
    def on_action(self, q_id, request):
        """LEGACY: ``<Enqueue action=...>`` callback for the old Twilio-Queue
        caller path.

        The standard inbound voice path no longer emits ``<Enqueue>`` (the
        caller now joins the per-task conference in :meth:`render`), so this
        is unreachable for new calls and abandon detection has moved to the
        conference statusCallback (controllers/webhooks.py::
        task_conference_status). Retained — with its route — only so any
        in-flight Twilio webhook from a call placed before the upgrade still
        gets a clean response. Do not wire new behavior here.

        QueueResult tells us why they left:
        - 'bridged': Connected to agent (success!)
        - 'hangup': Caller hung up (abandoned)
        - 'error': System error
        - 'redirected': Call was redirected
        - 'system-hangup': Twilio ended the call
        """
        q = self.sudo().browse(q_id)
        debug(self, 'On queue action: %s' % json.dumps(request, indent=2))

        # Update sid
        q.write({
            'sid': request.get('QueueSid'),
        })

        caller_sid = request.get('CallSid')
        queue_result = request.get('QueueResult', '')

        task = self.env['connect.task'].sudo().search([
            ('caller_sid', '=', caller_sid),
            ('queue_id', '=', q.id),
            ('state', 'in', ('pending', 'offered')),
        ], limit=1)

        if task:
            if queue_result == 'hangup':
                # Caller hung up while waiting.
                task.write({
                    'state': 'abandoned',
                    'ended_at': fields.Datetime.now(),
                    'abandoned_at': fields.Datetime.now(),
                })
                logger.info('Task %s abandoned - caller hung up', task.id)
            elif queue_result == 'error':
                error_code = request.get('ErrorCode', 'Unknown')
                error_msg = request.get('ErrorMessage', 'No message provided')
                full_error = f'Queue error [{error_code}]: {error_msg}'
                logger.error('Queue %s error for caller %s', q.name, caller_sid)
                logger.error('Error details: %s', full_error)
                logger.error(
                    'Full request: %s',
                    json.dumps(sanitize_payload(request), indent=2))
                task.write({
                    'state': 'failed',
                    'ended_at': fields.Datetime.now(),
                })
        else:
            if queue_result == 'error':
                error_code = request.get('ErrorCode', 'Unknown')
                error_msg = request.get('ErrorMessage', 'No message provided')
                logger.error(
                    'Queue %s error - no task found for caller %s',
                    q.name, caller_sid)
                logger.error('Error [%s]: %s', error_code, error_msg)
                logger.error(
                    'Full request: %s',
                    json.dumps(sanitize_payload(request), indent=2))

        if q.disconnect_app:
            return q.disconnect_app.render(request)
        else:
            return pretty_xml('<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>')

    @api.model
    def render_wait_app(self, q_id, request):
        """Conference WAIT loop for the standard inbound voice caller.

        The caller is ALREADY holding inside the per-task conference (placed
        there by :meth:`render`); this is the conference ``waitUrl`` Twilio
        re-requests while the caller waits for an agent. It returns only
        conference-waitUrl-legal verbs (``<Say>``/``<Play>``/``<Pause>``/
        ``<Redirect>``) — Twilio ignores ``<Gather>``/``<Record>``/
        ``<Hangup>`` for a waiting participant, so overflow + callback-offer
        are driven by REST-redirecting the caller leg out of the conference
        (see :meth:`_render_conference_wait`).

        connect.task is the single source of truth. The task is normally
        created in :meth:`render`; we resolve it here and create defensively
        (idempotent on caller_sid) so a waitUrl that fires first never drops
        the call.
        """
        debug(self, 'Render Wait App: {}'.format(json.dumps(request, indent=2)))
        q = self.sudo().browse(q_id)
        task = q._get_or_create_inbound_task(request)
        if not task:
            return pretty_xml(
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Response><Pause length="10"/></Response>')
        return q._render_conference_wait(task, request)

    def _get_or_create_inbound_task(self, request):
        """Idempotently resolve (or create) the connect.task for an inbound
        voice caller and guarantee its ``conference_name`` is established.

        Returns the task. ``conference_name`` is set BEFORE any agent dial so
        the caller and every agent leg join the SAME per-task conference —
        the core of the dead-air fix.

        The dispatcher fires synchronously from connect.task.create; an inline
        agent dial would set conference_name via the same idempotent helper,
        so the name is stable regardless of ordering.
        """
        self.ensure_one()
        Task = self.env['connect.task'].sudo()
        caller_sid = request.get('CallSid') if request else None
        task = self.env['connect.task']
        if not caller_sid:
            # No CallSid means this is NOT a live inbound leg. Every render
            # path that reaches here without one is a dry run:
            #   connect.twilio.exten._get_twiml  — the developer-mode TwiML preview
            #                               on the extension form, which
            #                               calls dst.render({}) on read
            #   connect.settings click2call — exten.render() with no request
            #   health probes / manual renders
            # Creating a task on those mints a PHANTOM: no caller_sid, no
            # caller_number, so no webhook can ever match it and abandon it,
            # while entered_at makes it age to the front of the queue and
            # absorb offers no agent can answer. Render the hold TwiML
            # without enqueuing anything instead (queue.render treats an
            # empty task as "no work" and returns a <Pause>).
            logger.info(
                '[dispatcher] event=task_create_skipped queue_id=%s '
                'reason=no_call_sid', self.id)
            return task
        task = Task.search([
            ('caller_sid', '=', caller_sid),
            ('queue_id', '=', self.id),
            ('state', 'in', ('pending', 'offered', 'assigned')),
        ], limit=1)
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
                'caller_sid': caller_sid,
                'caller_number': request.get('From'),
                'caller_from_uri': request.get('From'),
                'state': 'pending',
                'required_skill_ids': task_required,
            })
            logger.info(
                '[dispatcher] event=task_created task_id=%s queue_id=%s',
                task.id, self.id)
        task._ensure_conference_name()
        return task

    def _conf_status_url(self):
        """Absolute URL of the standard-path conference statusCallback.

        Shared by the caller leg (queue.render) and the agent leg
        (dispatcher._dial_agent_standard) so all participant events for a
        task land on the same handler (controllers/webhooks.py::
        task_conference_status).
        """
        api_url = self.env['connect.settings'].sudo().get_param('api_url') or ''
        return urljoin(
            api_url, 'twilio/webhook/queue/task_conference_status')

    def _caller_conference_twiml(self, task):
        """Caller-leg TwiML: join the per-task conference and hold on the
        waitUrl until an agent (``startConferenceOnEnter=true``) joins.

        Conference flags (caller leg):
          startConferenceOnEnter=false — conference does NOT start (caller
            hears the waitUrl hold loop) until an agent joins.
          endConferenceOnExit=true     — caller hangup tears the room down,
            releasing the agent leg.
          beep=false                   — no join beep.

        The conference ``statusCallback`` drives caller abandon detection +
        Conference SID capture for supervisor monitor/coach/barge.
        """
        self.ensure_one()
        conference_name = task._ensure_conference_name()
        wait_url = self.wait_url
        conf_status_url = self._conf_status_url()
        # One-time entry greeting BEFORE the <Dial><Conference>: it plays once
        # on entry, then the caller joins the conference and hears the hold
        # loop. The conference XML below is left intact; we only prepend the
        # greeting verb.
        greeting_xml = self._greeting_verb_xml(task)
        twiml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Response>'
            f'{greeting_xml}'
            '<Dial>'
            f'<Conference startConferenceOnEnter="false" '
            f'endConferenceOnExit="true" beep="false" '
            f'waitUrl="{wait_url}" waitMethod="POST" '
            f'statusCallback="{conf_status_url}" '
            f'statusCallbackEvent="start end join leave" '
            f'statusCallbackMethod="POST">{conference_name}</Conference>'
            '</Dial>'
            '</Response>'
        )
        debug(self, 'Caller conference render: {}'.format(pretty_xml(twiml)))
        return pretty_xml(twiml)

    def _render_conference_wait(self, task, request):
        """Conference waitUrl body: overflow / callback-offer / position+music.

        Only ``<Say>``/``<Play>``/``<Pause>``/``<Redirect>`` are honored by
        Twilio for a waiting conference participant. Overflow and the
        callback-offer IVR (which need ``<Hangup>``/``<Record>``/``<Gather>``)
        are therefore performed by REST-redirecting the caller leg OUT of the
        conference; this handler returns the in-conference hold loop.
        """
        self.ensure_one()
        caller_sid = (
            (request.get('CallSid') if request else None) or task.caller_sid)

        # Max-wait overflow — re-evaluated every waitUrl re-poll (the
        # <Redirect/> loop), mirroring the old <Enqueue> wait loop. The
        # state guard stops a re-poll AFTER overflow already fired (state is
        # now timed_out / failed) from pushing a second overflow TwiML, which
        # could interrupt an in-progress voicemail <Record>.
        if (self.max_wait_time and self.max_wait_time > 0 and task.entered_at
                and task.state in ('pending', 'offered')):
            wait_duration = (
                fields.Datetime.now() - task.entered_at).total_seconds()
            if wait_duration >= self.max_wait_time:
                logger.info(
                    '[queue] event=conference_overflow task_id=%s queue_id=%s '
                    'wait=%ss max=%ss', task.id, self.id, int(wait_duration),
                    self.max_wait_time)
                overflow_twiml = self._handle_queue_overflow(task)
                self._push_twiml_to_call(caller_sid, overflow_twiml, task)
                return self._wait_hold_twiml(task)

        # Callback offer (set by an EWT workflow rule) — one-shot IVR.
        # Clear callback_offer_eligible BEFORE pushing the offer so a waitUrl
        # re-poll (the caller is REST-redirected out, then re-joins on no
        # input) does not see the flag still True and extract the caller again
        # — an infinite extraction loop that leaves a dialed agent in an empty
        # room. callback_offer_eligible is a stored, writable Boolean on
        # connect.task, so writing False is the correct one-shot guard.
        if (task.callback_offer_eligible
                and self.callback_offer_audio_id):
            logger.info(
                '[queue] event=conference_callback_offer task_id=%s '
                'queue_id=%s', task.id, self.id)
            task.sudo().write({'callback_offer_eligible': False})
            offer_twiml = self._render_callback_offer_twiml(task)
            self._push_twiml_to_call(caller_sid, offer_twiml, task)
            return self._wait_hold_twiml(task)

        # Custom wait app overrides the default loop.
        if self.wait_app:
            return self.wait_app.render(request)

        return self._wait_hold_twiml(task, announce_position=True)

    def _wait_hold_twiml(self, task, announce_position=False):
        """In-conference hold loop — conference-waitUrl-legal verbs only.

        Optionally announces queue position, plays the hold music, then
        ``<Redirect/>``s so Twilio re-requests the waitUrl (the re-poll loop
        that re-evaluates max-wait overflow each iteration).
        """
        self.ensure_one()
        parts = ['<?xml version="1.0" encoding="UTF-8"?>', '<Response>']
        if announce_position and task.entered_at:
            position = self.env['connect.task'].sudo().search_count([
                ('queue_id', '=', self.id),
                ('state', '=', 'pending'),
                ('entered_at', '<', task.entered_at),
            ]) + 1
            # Position 1 keeps the "You are next in line." literal in code;
            # position > 1 renders via the operator-managed position_audio_id
            # ({position} substituted in code — see _position_verb_xml).
            if position > 1:
                parts.append(self._position_verb_xml(task, position))
            else:
                parts.append('<Say>You are next in line.</Say>')
        parts.append(f'<Play>{self._get_wait_music_url(record=task)}</Play>')
        parts.append('<Redirect/>')
        parts.append('</Response>')
        return pretty_xml(''.join(parts))

    def _push_twiml_to_call(self, caller_sid, twiml, task=None):
        """REST-redirect a live call leg to new TwiML (interrupts ``<Dial>``).

        Used to pull the caller OUT of the conference for the overflow action
        or the callback-offer IVR — flows that need verbs Twilio does not
        honor inside a conference waitUrl. Stamps ``caller_redirected_at`` so
        the conference participant-leave abandon path does not mistake the
        deliberate exit for a hangup. Logged-loud; never raises into the
        waitUrl response path.
        """
        if not caller_sid:
            logger.warning(
                '[webhooks] event=caller_redirect_no_sid queue_id=%s', self.id)
            return False
        if task:
            try:
                task.sudo().write(
                    {'caller_redirected_at': fields.Datetime.now()})
            except Exception:
                logger.exception(
                    '[webhooks] event=caller_redirect_stamp_failed '
                    'task_id=%s', task.id)
        try:
            client = self.env['connect.settings'].get_client()
            client.calls(caller_sid).update(twiml=twiml)
            logger.info(
                '[webhooks] event=caller_redirected sid=%s queue_id=%s',
                caller_sid, self.id)
            return True
        except Exception:
            logger.exception(
                '[webhooks] event=caller_redirect_failed sid=%s queue_id=%s',
                caller_sid, self.id)
            return False

    def _render_callback_offer_twiml(self, task):
        """IVR branch when a callback workflow rule has fired.

        Plays the queue's callback_offer_audio_id (if configured), gathers
        a 1-key choice, and routes the caller into the request_callback
        handler. The choice is one-shot (caller stays or accepts; we do
        not re-offer mid-wait).

        This TwiML runs on the caller leg AFTER it has been REST-redirected
        OUT of the conference (a conference waitUrl cannot host a ``<Gather>``).
        On no input the caller is RE-JOINED into the same per-task conference
        so they resume holding for an agent.
        """
        from twilio.twiml.voice_response import VoiceResponse
        self.ensure_one()
        api_url = self.env['connect.settings'].sudo().get_param('api_url')
        callback_url = urljoin(
            api_url, 'twilio/webhook/queue/request_callback')
        response = VoiceResponse()
        gather = response.gather(
            num_digits=1, action=callback_url, method='POST', timeout=5)
        try:
            self.callback_offer_audio_id.play_on(gather, record=task)
        except Exception:
            logger.exception(
                '[phase4] event=callback_offer_audio_failed '
                'task_id=%s queue_id=%s', task.id, self.id)
            gather.say(
                'Estimated wait exceeds our threshold. '
                'Press 1 to receive a callback when an agent is '
                'available, or stay on the line.')
        # No DTMF within the timeout → return the caller to the conference
        # hold (re-join the SAME per-task room). participant-join clears the
        # caller_redirected_at guard set when we redirected them out.
        conference_name = task._ensure_conference_name()
        dial = response.dial()
        dial.conference(
            conference_name,
            start_conference_on_enter=False,
            end_conference_on_exit=True,
            beep=False,
            wait_url=self.wait_url,
            wait_method='POST',
            status_callback=self._conf_status_url(),
            status_callback_event='start end join leave',
            status_callback_method='POST',
        )
        return pretty_xml(str(response))

    def _audio_verb_xml(self, audio, record, literal, fmt=None):
        """Return a single ``<Play>``/``<Say>`` verb (raw XML string) for a
        caller prompt, with an always-present literal ``<Say>`` fallback.

        Mirrors dispatcher._render_whisper_xml: a pre-rendered file/URL audio
        becomes ``<Play>url</Play>``; a twilio_tts audio becomes
        ``<Say>text</Say>``. ``fmt`` (a dict) applies str.format to the audio's
        static_text for SYNTHETIC tokens that are not connect.task field paths
        (e.g. {position}) — those audios must be is_dynamic=False so the
        connect.audio token validator does not reject them. When ``fmt`` is
        None and the audio is_dynamic, the native {field.path} template is
        resolved against ``record``. Never raises.
        """
        from xml.sax.saxutils import escape as _xml_escape
        if audio:
            try:
                # File/URL-backed audio (record/attachment/external_url) →
                # <Play>. twilio_tts has no media URL → fall through to <Say>.
                url = (audio.get_play_url(record=record)
                       if audio.source != 'twilio_tts' else None)
                if url:
                    return f'<Play>{url}</Play>'
                if fmt is not None:
                    text = (audio.static_text or '').format(**fmt)
                elif audio.is_dynamic:
                    text = audio._resolve_template(record)
                else:
                    text = audio.static_text or ''
                if text:
                    return f'<Say>{_xml_escape(text)}</Say>'
            except Exception:
                logger.exception(
                    '[queue] event=caller_prompt_render_failed queue_id=%s '
                    'audio_id=%s', self.id, audio.id)
        return f'<Say>{_xml_escape(literal)}</Say>'

    def _greeting_verb_xml(self, task):
        """One-time entry greeting verb XML. Resolves the per-queue
        greeting_audio_id, falling back to the seeded global record and then
        to a literal. Returns '' only when nothing at all is configured AND no
        seed exists (defensive — the seed ships with the module)."""
        self.ensure_one()
        literal = (
            'Thank you for calling. All of our agents are currently busy. '
            'Please hold and the next available agent will assist you.')
        audio = self.greeting_audio_id or self.env.ref(
            'connect_enqueue.audio_queue_greeting', raise_if_not_found=False)
        return self._audio_verb_xml(audio, task, literal)

    def _position_verb_xml(self, task, position):
        """Position-announcement verb XML for position > 1. {position} is a
        SYNTHETIC token (no connect.task field), so it is substituted via
        str.format here. Position 1 is handled by the caller as a literal."""
        self.ensure_one()
        literal = f'You are number {position} in the queue.'
        audio = self.position_audio_id or self.env.ref(
            'connect_enqueue.audio_queue_position', raise_if_not_found=False)
        return self._audio_verb_xml(
            audio, task, literal, fmt={'position': position})

    def _get_wait_music_url(self, record=None):
        self.ensure_one()
        if self.wait_music_audio_id:
            try:
                play_url = self.wait_music_audio_id.get_play_url(record=record)
                if play_url:
                    return play_url
            except ValidationError:
                logger.exception(
                    '[queue] event=wait_music_audio_failed queue_id=%s audio_id=%s',
                    self.id, self.wait_music_audio_id.id)
        return DEFAULT_WAIT_MUSIC

    def _play_overflow_audio(self, response, holder, fallback_text):
        self.ensure_one()
        if self.overflow_audio_id:
            try:
                self.overflow_audio_id.play_on(response, record=holder)
                return
            except ValidationError:
                logger.exception(
                    '[queue] event=overflow_audio_failed queue_id=%s audio_id=%s task_id=%s',
                    self.id, self.overflow_audio_id.id, holder.id)
        response.say(fallback_text, voice=self.env['connect.settings'].get_system_voice())

    def _play_queue_prompt(self, response, audio, record, literal,
                           seed_xmlid=None):
        """Render a caller prompt onto a VoiceResponse/Gather via connect.audio
        with an always-present literal say-fallback. ``audio`` may be an empty
        per-queue field; when empty and ``seed_xmlid`` is given, the seeded
        global record is tried before the literal. Mirrors the established
        _play_overflow_audio idiom. Never raises."""
        self.ensure_one()
        rec = audio
        if not rec and seed_xmlid:
            rec = self.env.ref(seed_xmlid, raise_if_not_found=False)
        if rec:
            try:
                rec.sudo().play_on(response, record=record)
                return
            except Exception as exc:
                # "Never raises" applies to render failures only. A PG
                # concurrency error (utterance-row create conflict)
                # swallowed here leaves the transaction aborted and loses
                # the request's writes at commit — propagate for replay,
                # matching the controller-side _play_prompt contract.
                reraise_if_concurrency_retry(exc)
                logger.exception(
                    '[queue] event=caller_prompt_failed queue_id=%s '
                    'seed=%s', self.id, seed_xmlid)
        response.say(
            literal, voice=self.env['connect.settings'].get_system_voice())

    def _handle_queue_overflow(self, holder):
        """Handle caller who exceeded max wait time.

        `holder` is always a connect.task.
        """
        from twilio.twiml.voice_response import VoiceResponse
        self.ensure_one()
        response = VoiceResponse()

        if self.overflow_action == 'voicemail':
            self._play_overflow_audio(
                response, holder,
                'Please leave a message after the tone.')
            # Without a recordingStatusCallback the recording lands in
            # Twilio storage and is never ingested (A-06). Reuse the CE
            # voicemail route (mirroring connect/models/callflow.py): it
            # resolves the caller leg's connect.channel by CallSid and
            # files the recording on its connect.call — voicemail kanban,
            # storage transfer, notification email — no duplicate
            # ingestion path here.
            api_url = self.env['connect.settings'].sudo().get_param(
                'api_url')
            vm_status_url = urljoin(
                api_url, 'twilio/webhook/vm_recordingstatus')
            response.record(
                max_length=120, finish_on_key='#', play_beep=True,
                recording_status_callback=vm_status_url,
                recording_status_callback_method='POST')
            holder.write({
                'state': 'timed_out',
                'ended_at': fields.Datetime.now(),
            })
        elif self.overflow_action == 'callback':
            self._play_overflow_audio(
                response, holder,
                'All agents are unavailable right now.')
            # Route through the same mint+deliver path as the
            # caller-initiated callback offer, so the promise is real: the
            # caller gets a PIN and rejoins at their saved position, rather
            # than a callback that no live code makes
            # (check_and_call_pending_callbacks is a documented no-op).
            # Applies regardless of callback_mode — direct_connect
            # outbound initiation is unwired, so PIN rejoin is the only
            # callback mechanism that exists.
            holder.request_callback(holder.caller_number)
            self._play_queue_prompt(
                response, self.overflow_callback_audio_id, holder,
                'Your position in the queue has been saved. We will send '
                'you a message with your P. I. N. Call back and enter '
                'your P. I. N. to rejoin at your saved position. '
                'Goodbye.',
                seed_xmlid='connect_enqueue.audio_callback_pin_saved')
            response.hangup()
        else:  # hangup
            self._play_overflow_audio(
                response, holder, DEFAULT_OVERFLOW_MESSAGE)
            response.hangup()
            holder.write({
                'state': 'timed_out',
                'ended_at': fields.Datetime.now(),
            })

        logger.info(
            'Task %s overflow handled: action=%s, wait=%ss',
            holder.id, self.overflow_action, self.max_wait_time)
        return str(response)

    def render(self, request=None, params=None):
        """Standard inbound voice entry point.

        Places the caller into the per-task Twilio CONFERENCE (NOT an
        ``<Enqueue>`` Twilio Queue) so the caller and the agent — dialed into
        the SAME room by the dispatcher — actually bridge. The caller holds
        on the conference waitUrl until an agent joins. This replaces the
        legacy split where the caller sat in an <Enqueue> queue while the
        agent answered into an empty conference (dead air).
        """
        self.ensure_one()
        request = request or {}
        # The inbound number webhook runs as the restricted
        # ``connect.user_connect_webhook`` user, which cannot read
        # connect.queue.required.skill or write connect.task. Operate on a
        # sudo recordset for task creation + conference TwiML, mirroring
        # render_wait_app (which already sudo-browses the queue).
        queue = self.sudo()
        task = queue._get_or_create_inbound_task(request)
        if not task:
            logger.warning(
                '[webhooks] event=render_no_caller_sid queue_id=%s', queue.id)
            hold_xml = queue._audio_verb_xml(
                queue.env.ref('connect_enqueue.audio_sys_please_hold',
                              raise_if_not_found=False),
                None, 'Please hold.')
            return pretty_xml(
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<Response>{hold_xml}'
                '<Pause length="5"/></Response>')
        return queue._caller_conference_twiml(task)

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

    def _call_customer_for_direct_connect(self, entry):
        """
        Call the customer back and bridge them into the per-entry conference.
        Used for direct-connect callback mode.

        The customer's leg, on answer, is parked in the same conference name
        (entry.conference_name) that the PIN-rejoin flow uses. Dispatch then
        proceeds via _dispatch_bridge_entry — exactly the same code path as
        a returning PIN-redeemer. This is what preserves the original
        entered_at against the agent pool.

        AMD is async + DetectMessageEnd; voicemail/fax answers are reverted
        in the outbound_amd_status webhook without bridging.
        """
        self.ensure_one()

        if entry.status != 'callback_pending':
            logger.warning(f'Entry {entry.id} not in callback_pending status, skipping direct connect')
            return

        client = self.env['connect.settings'].get_client()

        # Pre-cache prompts so the conference TwiML returns a stable URL.
        try:
            entry._precache_bridge_audio()
        except Exception:
            logger.exception('Pre-cache failed for entry %s; falling back to <Say>.', entry.id)

        # Get from number
        from_number_rec = self.env['connect.twilio.outgoing_callerid'].search(
            [('is_default', '=', True)], limit=1)
        from_number = from_number_rec.number or False

        bridge_status_url = self._bridge_url('bridge_status')
        bridge_wait_url = self._bridge_url(f'bridge_wait/{entry.id}')
        outbound_status_url = self._bridge_url('outbound_callback_status')
        outbound_amd_url = self._bridge_url('outbound_amd_status')

        # Build TwiML with VoiceResponse so welcome_back_audio_id can be
        # spliced in. Caller leg has endConferenceOnExit=false because we
        # tear down explicitly via the bridge_caller_status webhook so the
        # conference can outlive an early caller hangup mid-bridge.
        from twilio.twiml.voice_response import VoiceResponse
        response = VoiceResponse()
        welcome_audio = self.welcome_back_audio_id
        if welcome_audio:
            try:
                welcome_audio.play_on(response, record=entry)
            except Exception:
                logger.exception(
                    'welcome_back_audio_id play_on failed for entry %s; '
                    'falling back to <Say>.', entry.id)
                response.say('Hello! An agent is now available to help you. '
                             'Please hold while we connect you.')
        else:
            # Single-line escape hatch when audio is unconfigured.
            response.say('Hello! An agent is now available to help you. '
                         'Please hold while we connect you.')

        caller_status_url = self._bridge_url(
            f'bridge_caller_status/{entry.id}')
        # Dial-level statusCallback gives us caller-leg terminal events
        # so we can detect mid-bridge caller hangups. The call-level
        # status_callback below covers initiation/ringing/completed too.
        dial = response.dial(action=caller_status_url, method='POST')
        dial.conference(
            entry.conference_name,
            start_conference_on_enter=False,
            end_conference_on_exit=False,
            wait_url=bridge_wait_url,
            wait_method='POST',
            status_callback=bridge_status_url,
            status_callback_event='start end join leave mute',
            status_callback_method='POST',
        )
        twiml = str(response)

        try:
            call = client.calls.create(
                to=entry.callback_number,
                from_=from_number,
                twiml=twiml,
                status_callback=outbound_status_url,
                status_callback_event=['initiated', 'ringing', 'answered', 'completed'],
                status_callback_method='POST',
                machine_detection='DetectMessageEnd',
                async_amd='true',
                async_amd_status_callback=outbound_amd_url,
                async_amd_status_callback_method='POST',
            )

            # Track the outbound leg in its own field so caller_sid stays
            # the original inbound CallSid for audit / lookups.
            # Entry transitions: callback_pending -> connecting on outbound
            # creation; -> bridge_waiting on Twilio in-progress + AMD human/unknown.
            entry.write({
                'outbound_call_sid': call.sid,
                'status': 'connecting',
                'caller_connected': True,
                'connecting_at': fields.Datetime.now(),
            })

            logger.info('Direct-connect callback initiated for entry %s, call SID: %s', entry.id, call.sid)

        except Exception as e:
            logger.exception('Failed to call customer for direct-connect callback: %s', e)
            # Don't mark failed — let the retry counter govern; revert to pending.
            entry.write({
                'callback_attempts': entry.callback_attempts + 1,
                'status': 'callback_pending',
            })
            raise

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
