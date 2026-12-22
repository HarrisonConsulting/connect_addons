# -*- coding: utf-8 -*-
"""connect.task — the unit of work the dispatcher offers to an agent.

The fairness invariant I1 (entered_at immutable) is preserved via a BEFORE
UPDATE trigger installed on the connect_task table.

State machine: pending -> offered -> assigned -> completed | abandoned |
                timed_out | failed.

Conference integration: EVERY voice task bridges in a per-task Twilio
conference named ``conference_name`` (``task-{db8}-{id}``). The standard
inbound caller is placed into that conference at caller-entry (queue.render)
holding on the waitUrl; the dispatcher dials each agent leg into the SAME
room (dispatcher._dial_agent_standard). Bridge-mode tasks (returning
callbacks) carry is_bridge=True + bridge_entry_id + conference_sid and use
the same conference TwiML via _dial_agent_for_bridge.

task_channel is `related='queue_id.task_channel'` so the queue's channel
taxonomy flows naturally across voice/chat/sms/email.
"""

import logging
import secrets
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from odoo.addons.connect_pbx.tools import reraise_if_concurrency_retry
from odoo.addons.connect.models.channel import CALL_END_STATUSES

_logger = logging.getLogger(__name__)


# DB-level invariant: entered_at is immutable once set (fairness invariant I1).
# Installed via _auto_init() and dropped via uninstall_hook in
# models/hooks.py.
_TASK_ENTERED_AT_TRIGGER_FN = """
CREATE OR REPLACE FUNCTION connect_task_entered_at_immutable()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'entered_at is immutable once set (connect_enqueue fairness invariant I1)';
END;
$$ LANGUAGE plpgsql;
"""

_TASK_ENTERED_AT_TRIGGER = """
DROP TRIGGER IF EXISTS connect_task_entered_at_trigger ON connect_task;
CREATE TRIGGER connect_task_entered_at_trigger
    BEFORE UPDATE ON connect_task
    FOR EACH ROW
    WHEN (OLD.entered_at IS NOT NULL AND NEW.entered_at IS DISTINCT FROM OLD.entered_at)
    EXECUTE FUNCTION connect_task_entered_at_immutable();
"""


class ConnectTask(models.Model):
    _name = 'connect.task'
    _description = 'Connect Task'
    _order = 'entered_at, id'
    _rec_name = 'caller_sid'

    # ------------------------------------------------------------------
    # Core
    # ------------------------------------------------------------------
    queue_id = fields.Many2one(
        'connect.queue', required=True, ondelete='restrict', index=True,
        help='Queue this task belongs to.',
    )
    team_id = fields.Many2one(
        'connect.team', related='queue_id.team_id',
        store=True, index=True, readonly=True,
        help='Denormalized for record-rule speed. Recomputes on '
             'queue_id.team_id change.')
    original_team_id = fields.Many2one(
        'connect.team', string='Original Team',
        ondelete='restrict', index=True, readonly=False,
        help='Snapshot of queue.team_id at task creation. Immutable '
             'post-create. Used by the cross-team escalation visibility '
             'rule (D6) so the originating supervisor still sees an '
             'escalated task historically.')
    task_channel = fields.Selection(
        related='queue_id.task_channel', store=True, index=True,
        help='Channel taxonomy (voice/chat/sms/email). Options are defined '
             'on connect.queue.task_channel; this related field mirrors them.',
    )

    # ------------------------------------------------------------------
    # Channel-specific identifiers + activity tracking
    # ------------------------------------------------------------------
    twilio_conversation_sid = fields.Char(
        index=True,
        help='Twilio Conversations SID for chat/sms tasks. Populated by '
             'the conversations webhook on incoming.',
    )
    mail_thread_model = fields.Char(
        help='Polymorphic model name for the linked mail.thread record '
             '(e.g. helpdesk.ticket, crm.lead).',
    )
    mail_thread_res_id = fields.Integer(
        help='Polymorphic record ID for the linked mail.thread record.',
    )
    session_idle_seconds = fields.Integer(
        default=0,
        help='Seconds since last activity. The chat/sms reconciler closes '
             'tasks where this exceeds queue.session_idle_timeout.',
    )
    last_activity_at = fields.Datetime(
        help='Last message/email/event on this task. Updated by the '
             'channel-specific webhooks.',
    )

    # ------------------------------------------------------------------
    # Caller / payload
    # ------------------------------------------------------------------
    caller_number = fields.Char(index=True)
    caller_sid = fields.Char(index=True, help='Original Twilio CallSid.')
    caller_from_uri = fields.Char(help='Full From URI from Twilio.')
    payload = fields.Json(default=lambda self: {}, help='Channel-specific data.')

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    state = fields.Selection([
        ('pending', 'Pending'),
        ('offered', 'Offered'),
        ('assigned', 'Assigned'),
        ('completed', 'Completed'),
        ('abandoned', 'Abandoned'),
        ('timed_out', 'Timed Out'),
        ('failed', 'Failed'),
    ], default='pending', required=True, index=True)
    entered_at = fields.Datetime(
        required=True, default=fields.Datetime.now, index=True,
        help='When the task entered the queue. Immutable once set (I1).',
    )
    assigned_at = fields.Datetime(index=True)
    ended_at = fields.Datetime(index=True)
    abandoned_at = fields.Datetime(index=True)

    # ------------------------------------------------------------------
    # Routing
    # ------------------------------------------------------------------
    required_skill_ids = fields.One2many(
        'connect.task.required.skill', 'task_id',
        help='Skills the agent must hold (with minimum level) to be eligible.',
    )
    priority = fields.Integer(
        default=0, index=True,
        help='Base priority. The workflow rule engine may compute a higher '
             'effective_priority via aging and rule effects.',
    )

    # ------------------------------------------------------------------
    # Effective priority + aging + interflow flag
    # ------------------------------------------------------------------
    effective_priority = fields.Integer(
        default=0, index=True,
        help='Computed by the workflow rule engine + aging boost. The '
             'dispatcher orders pending candidates by this DESC.',
    )
    priority_recomputed_at = fields.Datetime(
        help='Timestamp of the last engine evaluation.',
    )
    priority_trace = fields.Json(
        default=lambda self: [],
        help='List of {rule_id, rule_name, matched_at, priority_before, '
             'priority_after, effect_delta} entries from the rule engine.',
    )
    # Human-readable rendering of priority_trace for the form view.
    # The Json column remains the source of truth; this computed field
    # renders one line per trace entry so operators can read the rule
    # history without scanning JSON syntax.
    priority_trace_display = fields.Text(
        compute='_compute_priority_trace_display',
        help='Pretty-printed rule-by-rule history. Source: priority_trace.',
    )
    escalated = fields.Boolean(
        default=False, copy=False,
        help='Set by an interflow rule when the task moves to a different '
             'queue. Prevents re-escalation loops.',
    )

    # ------------------------------------------------------------------
    # Bridge mode (returning callback callers)
    # ------------------------------------------------------------------
    is_bridge = fields.Boolean(
        index=True,
        help='Returning callback caller; agent leg uses the conference-'
             'bridge TwiML.',
    )
    # Plain Integer rather than a Many2one — connect.queue.entry does
    # not exist. Retained for audit only; no live references resolve
    # through it.
    bridge_entry_id = fields.Integer(
        help='Original connect.queue.entry id for migrated bridge-mode '
             'tasks. Informational only.',
    )
    conference_sid = fields.Char(
        index=True,
        help='Twilio Conference SID. Populated on the first conference '
             'status webhook for all accepted tasks: bridge tasks via '
             'bridge_status, standard tasks via task_conference_status. '
             'Required for supervisor monitor/coach/barge actions to '
             'resolve the Twilio Conference Participant API contract.',
    )
    conference_name = fields.Char(
        help='Stable Twilio conference room name. For the standard inbound '
             'voice path it is set at caller-entry (queue.render) so the '
             'caller and every agent leg join the SAME per-task room; for '
             'bridge re-entry it names the returning-caller conference.',
    )
    caller_redirected_at = fields.Datetime(
        copy=False,
        help='Set when the caller leg is intentionally redirected OUT of '
             'the per-task conference via the Twilio REST API (overflow '
             'action or callback-offer IVR). The conference participant-'
             'leave abandon path consults this so a deliberate redirect is '
             'not mistaken for a hangup. Cleared when the caller rejoins.',
    )

    # ------------------------------------------------------------------
    # Callback / PIN-redemption surface
    # ------------------------------------------------------------------
    # The PIN-redemption flow (controllers/webhooks.py::queue_verify_pin)
    # works against these fields.
    callback_pin = fields.Char(
        string='Callback PIN', size=6, index=True,
        help='6-digit PIN delivered to the caller for queue rejoin.')
    callback_pin_expires_at = fields.Datetime(
        index=True,
        help='callback_sent_at + queue.callback_pin_ttl_minutes.')
    callback_sent_at = fields.Datetime(
        help='When the callback message/voice prompt was delivered.')
    callback_pin_redeemed_at = fields.Datetime(
        help='Timestamp the PIN was redeemed (one-shot).')
    callback_attempts = fields.Integer(
        default=0,
        help='Number of outbound callback dial attempts (direct_connect).')
    callback_number = fields.Char(
        string='Callback Number', index=True,
        help='Phone number to dial back; defaults to caller_number.')
    callback_method = fields.Selection(
        [('sms', 'SMS'), ('voice', 'Voice')], default='sms',
        help='Delivery channel for the PIN.')
    callback_requested = fields.Boolean(
        help='True once the caller has explicitly opted into a callback.')
    redeemer_call_sid = fields.Char(
        index=True,
        help='Twilio CallSid of the dial-back leg in the PIN-rejoin flow.')
    outbound_call_sid = fields.Char(
        index=True,
        help='Twilio CallSid of the system-initiated outbound leg in '
             'direct-connect mode.')

    # pin_spoken renders the PIN as space-separated digits for Twilio TTS
    # (e.g. "1 2 3 4 5 6"). Audio templates in data/audio_defaults.xml
    # render against connect.task.
    pin_spoken = fields.Char(
        compute='_compute_pin_spoken',
        help='Space-separated digit form of callback_pin for TTS rendering.')

    # Whisper-template tokens: computed so connect.audio is_dynamic=True
    # validator accepts them as known fields on connect.task. The
    # dispatcher's _render_whisper_xml reads these when rendering the
    # agent-leg <Play> TwiML.
    caller_name = fields.Char(
        compute='_compute_caller_name',
        help='Display name from caller_partner_id; "unknown caller" otherwise.')
    caller_number_spoken = fields.Char(
        compute='_compute_caller_number_spoken',
        help='Space-separated digit form of caller_number for TTS rendering.')
    queue_name = fields.Char(
        compute='_compute_queue_name',
        help='Mirrored queue_id.name for whisper TTS template substitution.')

    @api.depends('callback_pin')
    def _compute_pin_spoken(self):
        for rec in self:
            pin = rec.callback_pin or ''
            rec.pin_spoken = ' '.join(str(pin)) if pin else False

    @api.depends('caller_partner_id.name')
    def _compute_caller_name(self):
        for rec in self:
            rec.caller_name = rec.caller_partner_id.name or 'unknown caller'

    @api.depends('caller_number')
    def _compute_caller_number_spoken(self):
        for rec in self:
            num = rec.caller_number or ''
            rec.caller_number_spoken = ' '.join(str(num)) if num else ''

    @api.depends('queue_id.name')
    def _compute_queue_name(self):
        for rec in self:
            rec.queue_name = rec.queue_id.name or ''

    # ------------------------------------------------------------------
    # Reservations
    # ------------------------------------------------------------------
    reservation_ids = fields.One2many(
        'connect.task.reservation', 'task_id',
    )
    current_reservation_id = fields.Many2one(
        'connect.task.reservation', ondelete='set null',
        help='Currently active offered/accepted reservation.',
    )
    assigned_agent_id = fields.Many2one(
        'connect.agent', index=True, ondelete='set null',
        help='Agent who accepted; set on reservation accept.',
    )

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------
    last_agent_id = fields.Many2one(
        'connect.agent', ondelete='set null',
        help='Most recent agent (used for last-agent routing).',
    )
    dial_attempts = fields.Integer(
        default=0, copy=False, readonly=True,
        help='Number of agent-dial offers made for this task. Bounded by '
             'queue.max_dial_attempts so a target that never answers '
             '(a deregistered SIP/client endpoint) cannot be redialed '
             'indefinitely.',
    )
    hunt_exhausted_at = fields.Datetime(
        copy=False, readonly=True,
        help='When the agent hunt was stopped by the attempt/duration cap. '
             'Set once; the dispatcher refuses to re-offer afterwards.',
    )
    hunt_exhausted_reason = fields.Char(
        copy=False, readonly=True,
        help='Why the agent hunt stopped: caller_gone, max_attempts, '
             'max_duration, endpoints_unreachable or no_candidates.',
    )
    unreachable_attempts = fields.Integer(
        default=0, copy=False, readonly=True,
        help='Consecutive offers on this task whose agent leg died inside '
             'queue.unreachable_grace_seconds. Reset by any offer that '
             'genuinely rang (timed_out) or was declined. Bounded by '
             'queue.max_unreachable_attempts, which is what routes the '
             'caller to overflow instead of holding them while every '
             'candidate sits in the unreachable cooldown.',
    )
    unreachable_since = fields.Datetime(
        copy=False, readonly=True,
        help='When the current consecutive "unreachable" run started. Set '
             'alongside the first unreachable_attempts increment, cleared '
             'when the run resets. Bounded by '
             'queue.max_unreachable_hold_seconds, the time-based twin of '
             'max_unreachable_attempts: the attempt cap is paced by '
             'cooldown + sweep and can outlast the caller.',
    )
    candidates_empty_since = fields.Datetime(
        copy=False, readonly=True,
        help='Since when every dispatch found the candidate set empty for '
             'a dead-air reason (nobody staffed, skilled or out of '
             'cooldown; capacity-busy does not count). Cleared the moment '
             'a dispatch finds candidates. Bounded by '
             'queue.zero_candidate_overflow_seconds: a never-offered '
             'caller advances no attempt counter, so without this clock '
             'none of the counter-based hunt stops could ever fire for '
             'them and they would hold until max_wait_time.',
    )
    last_dispatch_at = fields.Datetime(
        copy=False, readonly=True,
        help='When this task was last handed to the dispatcher for '
             'offering. Paired with last_candidate_key to back off '
             'redispatch against an unchanged candidate set.',
    )
    last_candidate_key = fields.Char(
        copy=False, readonly=True,
        help='Sorted agent ids the last dispatch offered to. When the next '
             'dispatch computes the same key inside '
             'queue.redispatch_backoff_seconds, the offer is deferred to '
             'the pending sweep rather than fired immediately.',
    )
    short_abandon = fields.Boolean(
        compute='_compute_short_abandon', store=True,
        help='Abandoned within queue.short_abandon_seconds.',
    )
    wait_seconds = fields.Integer(
        compute='_compute_wait_seconds',
        help='How long the caller has been waiting: entered_at to the moment '
             'the task left the queue (assigned or ended), or to now while it '
             'is still waiting. Not stored — a live task ticks.',
    )

    @api.depends('entered_at', 'assigned_at', 'ended_at', 'abandoned_at')
    def _compute_wait_seconds(self):
        now = fields.Datetime.now()
        for rec in self:
            if not rec.entered_at:
                rec.wait_seconds = 0
                continue
            stop = rec.assigned_at or rec.ended_at or rec.abandoned_at or now
            rec.wait_seconds = max(
                0, int((stop - rec.entered_at).total_seconds()))

    # ------------------------------------------------------------------
    # Callback offer + caller identity
    # ------------------------------------------------------------------
    callback_offer_eligible = fields.Boolean(
        default=False, copy=False, index=True,
        help='Set by an offer_callback workflow rule when EWT or other '
             'condition matches. The IVR controller branches on this flag '
             'after enqueue to offer PIN/direct_connect.',
    )
    caller_partner_id = fields.Many2one(
        'res.partner', ondelete='set null', index=True,
        compute='_compute_caller_partner_id', store=True, readonly=False,
        help='Resolved caller identity. Used by last-agent routing and '
             'VIP detection; auto-resolved from caller_number against '
             'res.partner.phone / .mobile. Operator can override via '
             'direct write; the compute only fills when the field is '
             'empty so manual edits stick.',
    )

    @api.depends('caller_number', 'task_channel')
    def _compute_caller_partner_id(self):
        """Branch the partner lookup on ``task_channel`` so non-voice
        tasks resolve correctly.

        Voice / SMS  : caller_number is a phone — match phone / mobile.
        Email        : caller_number is an email address — match email.
        Chat         : caller_number is a chat-user identity — best
                       effort against res.partner.chat_user_id when the
                       deployment defines that field; otherwise skip.

        Manual writes are preserved (`readonly=False` + the early-return
        below). The compute only fills the field when it is empty so
        operator overrides stick.
        """
        Partner = self.env['res.partner'].sudo()
        for rec in self:
            if rec.caller_partner_id:
                # Preserve operator override.
                continue
            if not rec.caller_number:
                rec.caller_partner_id = False
                continue
            channel = rec.task_channel or 'voice'
            domain = []
            if channel in ('voice', 'sms'):
                domain = [
                    '|',
                    ('phone', '=', rec.caller_number),
                    ('mobile', '=', rec.caller_number),
                ]
            elif channel == 'email':
                domain = [('email', 'ilike', rec.caller_number)]
            elif channel == 'chat':
                # Best effort: the deployment may extend res.partner with
                # a `chat_user_id` field bound to the widget identity.
                # When the field is absent, fall back to skipping the
                # lookup (DEBUG log) — the operator can extend the
                # resolver via a custom override of this compute.
                if 'chat_user_id' in Partner._fields:
                    domain = [('chat_user_id', '=', rec.caller_number)]
                else:
                    _logger.debug(
                        '[task] event=caller_partner_resolve_skip '
                        'task_id=%s channel=chat reason=no_chat_user_id_field',
                        rec.id)
                    rec.caller_partner_id = False
                    continue
            else:
                # Unknown channel — skip resolution.
                _logger.debug(
                    '[task] event=caller_partner_resolve_skip '
                    'task_id=%s channel=%s reason=unknown_channel',
                    rec.id, channel)
                rec.caller_partner_id = False
                continue
            partner = Partner.search(domain, limit=1)
            rec.caller_partner_id = partner.id if partner else False

    # Composite index for the dispatcher's hot path:
    #   pending tasks for an agent's queues, ordered by entered_at.
    _state_idx = models.Index('(state, queue_id, entered_at)')
    # Priority-aware ordering: dispatcher's primary query is
    #   WHERE state='pending' AND queue_id = ANY(...) ORDER BY
    #   effective_priority DESC, entered_at, id
    # Composite keeps this an index-only scan even at scale.
    _dispatcher_idx = models.Index(
        '(state, effective_priority DESC, entered_at, id)')
    # Composite index for dashboard "open tasks per team" computes.
    # Per-field index on team_id covers point lookups; this composite
    # keeps the GROUP BY team_id, state aggregate index-only at scale.
    _team_state_idx = models.Index('(team_id, state)')

    @api.depends('priority_trace')
    def _compute_priority_trace_display(self):
        """Render the JSON trace as one line per entry.

        Format: `[matched_at] workflow / rule  before -> after  (delta)
        terminal`. Operators get a sortable-by-eye history without
        scanning JSON syntax. Empty trace renders empty string.
        """
        for rec in self:
            entries = rec.priority_trace or []
            lines = []
            for e in entries:
                # Defend against legacy / malformed trace entries
                # (string-typed, None) so opening a task form never
                # crashes the UI.

                if not isinstance(e, dict):
                    lines.append(str(e))
                    continue
                wf = e.get('workflow_name') or ''
                rule = e.get('rule_name') or ''
                before = e.get('priority_before')
                after = e.get('priority_after')
                delta = e.get('effect_delta')
                terminal = ' [TERMINAL]' if e.get('terminal') else ''
                ts = e.get('matched_at') or ''
                lines.append(
                    f'[{ts}] {wf} / {rule}  '
                    f'{before} -> {after}  ({delta:+}){terminal}'
                    if isinstance(delta, int) else
                    f'[{ts}] {wf} / {rule}  {before} -> {after}{terminal}'
                )
            rec.priority_trace_display = '\n'.join(lines)

    @api.depends('abandoned_at', 'entered_at', 'queue_id.short_abandon_seconds')
    def _compute_short_abandon(self):
        for rec in self:
            if rec.abandoned_at and rec.entered_at and rec.queue_id:
                window = rec.queue_id.short_abandon_seconds or 0
                wait = (rec.abandoned_at - rec.entered_at).total_seconds()
                rec.short_abandon = bool(window) and wait <= window
            else:
                rec.short_abandon = False

    # ------------------------------------------------------------------
    # entered_at immutability — DB trigger + Python defense-in-depth
    # ------------------------------------------------------------------

    def _auto_init(self):
        """Install the DB trigger that enforces entered_at immutability.

        CREATE OR REPLACE is idempotent; uninstall_hook drops both trigger
        and function so the schema is clean post-uninstall.
        """
        res = super()._auto_init()
        self.env.cr.execute(_TASK_ENTERED_AT_TRIGGER_FN)
        self.env.cr.execute(_TASK_ENTERED_AT_TRIGGER)
        return res

    def write(self, vals):
        """Python-side defense for the I1 invariant. The DB trigger remains
        authoritative; this layer raises a clean ValidationError before the
        write reaches Postgres.

        Emit a dashboard bus event when state actually transitions. Skipped
        on no-op writes. Multiple changed records in one write collapse to a
        single bus event via cr.precommit dedup in
        connect.queue._notify_dashboard_changed.

        Reject mutation of original_team_id once set (D6 fairness invariant
        for cross-team escalation visibility).
        """
        if 'entered_at' in vals:
            for rec in self:
                if rec.entered_at and vals['entered_at'] != rec.entered_at:
                    raise ValidationError(_(
                        'entered_at is immutable once set '
                        '(connect_enqueue fairness invariant I1).'))
        if 'original_team_id' in vals:
            new_val = vals['original_team_id']
            for rec in self:
                if rec.original_team_id and rec.original_team_id.id != new_val:
                    raise ValidationError(_(
                        'connect.task.original_team_id is immutable once '
                        'set (D6 fairness invariant for cross-team '
                        'escalation visibility).'))
        # Detect a real state transition before super(), comparing PRE-write
        # state against the incoming vals. If any record is actually
        # changing state, mark for dashboard refresh.
        notify = False
        if 'state' in vals:
            new_state = vals['state']
            for rec in self:
                if rec.state != new_state:
                    notify = True
                    break
        res = super().write(vals)
        if notify:
            self.env['connect.queue'].sudo()._notify_dashboard_changed()
        return res

    # ------------------------------------------------------------------
    # PIN-redemption + callback surface
    # ------------------------------------------------------------------

    def request_callback(self, caller_number=None):
        """The caller opted into callback-in-queue: mint the PIN, then
        deliver it. Single live entry point for BOTH the callback-offer
        IVR (controllers/webhooks.py::queue_request_callback) and the
        `callback` overflow action (queue._handle_queue_overflow)."""
        self.ensure_one()
        self._mint_callback_pin(caller_number)
        self._deliver_callback_pin()
        return self

    def _mint_callback_pin(self, caller_number=None):
        """Mint (or refresh) the callback PIN and stamp its TTL expiry.

        ``callback_pin_expires_at`` is what the redemption domain in
        :meth:`verify_pin_and_rejoin` filters on with ``('>', now)``.
        The entry-to-task migration (1.4.0) carried REDEMPTION over to
        connect.task but not minting: live code stamped
        ``callback_sent_at`` only, the expiry stayed NULL, and every
        fresh PIN read as expired — callback-in-queue was 100%
        non-functional for post-migration tasks. This is the writer.

        A re-request while an unredeemed PIN is live keeps that PIN
        (the caller may already hold its SMS/voice delivery) and only
        refreshes the TTL. A missing PIN, or one consumed by a previous
        redemption (rejoined caller overflowed into a second callback),
        mints fresh and re-arms redemption.
        """
        self.ensure_one()
        now = fields.Datetime.now()
        vals = {
            'callback_requested': True,
            'callback_sent_at': now,
            # Field help is the contract:
            # callback_sent_at + queue.callback_pin_ttl_minutes.
            'callback_pin_expires_at': now + timedelta(
                minutes=self.queue_id.callback_pin_ttl_minutes or 60),
        }
        if not self.callback_number:
            vals['callback_number'] = caller_number or self.caller_number
        if not self.callback_pin or self.callback_pin_redeemed_at:
            vals['callback_pin'] = self._generate_callback_pin()
            vals['callback_pin_redeemed_at'] = False
        self.write(vals)
        return self

    def _generate_callback_pin(self):
        """6-digit PIN from ``secrets`` (a guessable ``random`` PIN is a
        toll-fraud surface on a public webhook route).

        Collision guard: redemption matches ``(pin, callback_number)``
        with ``limit=1``, so a PIN duplicated across two live tasks for
        the same number would redeem the wrong one — and 'expired'
        misreporting is possible even across numbers. Regenerate while
        any OTHER task holds the same unredeemed PIN.
        """
        self.ensure_one()
        pin = None
        for _attempt in range(20):
            pin = f'{secrets.randbelow(10 ** 6):06d}'
            clash = self.sudo().search_count([
                ('id', '!=', self.id),
                ('callback_pin', '=', pin),
                ('callback_pin_redeemed_at', '=', False),
            ], limit=1)
            if not clash:
                return pin
        # 20 straight collisions means the unredeemed-PIN space is close
        # to saturated. Degrade to the last candidate — the redemption
        # domain still disambiguates by callback_number — rather than
        # fail the caller-facing flow.
        _logger.warning(
            '[task] event=callback_pin_space_saturated task_id=%s', self.id)
        return pin

    def _deliver_callback_pin(self):
        """Best-effort voice delivery of the PIN.

        Moved from controllers/webhooks.py (_task_request_callback) so
        the overflow path in models/queue.py can reuse it without a
        model-imports-controller inversion. Errors are logged, never
        raised into the caller-facing TwiML — except PG concurrency
        errors (see below).
        """
        self.ensure_one()
        try:
            from twilio.twiml.voice_response import VoiceResponse
            client = self.env['connect.settings'].get_client()
            from_rec = self.env['connect.twilio.outgoing_callerid'].sudo().search(
                [('is_default', '=', True)], limit=1)
            from_number = from_rec.number or False
            if not from_number:
                _logger.warning(
                    '[phase4] event=callback_pin_no_from_number task_id=%s',
                    self.id)
                return
            voice_response = VoiceResponse()
            ttl = self.queue_id.callback_pin_ttl_minutes or 60
            pin_spoken = ' '.join(list(self.callback_pin))
            # {pin_spoken} and {queue_id.callback_pin_ttl_minutes} are real
            # connect.task field paths (pin_spoken is a compute field), so the
            # seeded dynamic audio renders natively via play_on(record=task).
            self.queue_id._play_queue_prompt(
                voice_response,
                self.queue_id.pin_delivery_voice_audio_id, self,
                f'Your P. I. N. is {pin_spoken}. '
                f'This P. I. N. expires in {ttl} minutes.',
                seed_xmlid='connect_enqueue.audio_pin_delivery_voice')
            client.calls.create(
                to=self.callback_number,
                from_=from_number,
                twiml=str(voice_response),
            )
        except Exception as exc:
            # Best-effort applies to genuine delivery failures only. A PG
            # concurrency error swallowed here would leave the transaction
            # aborted, losing the callback_requested/PIN writes above at
            # commit — propagate it so the whole request is replayed.
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[phase4] event=callback_pin_delivery_failed task_id=%s',
                self.id)

    @api.model
    def verify_pin_and_rejoin(self, pin, caller_number, call_sid=False):
        """Verify PIN and route the caller into the bridge flow.

        ``call_sid`` is the redeemer leg's CallSid; when given, the task's
        leg-of-record is repointed to it (see the reset rationale below).

        Returns:
          - task recordset (state=pending, is_bridge=True) on valid+within
            TTL, reset so the immediate re-dispatch can actually offer it
          - 'expired' string on PIN/number match past TTL or already redeemed
          - False on no match
        """
        now = fields.Datetime.now()
        task = self.search([
            ('callback_pin', '=', pin),
            ('callback_number', '=', caller_number),
            ('callback_pin_redeemed_at', '=', False),
            ('callback_pin_expires_at', '>', now),
        ], limit=1)
        if task:
            # Rejoin reset. The redeemer is a LIVE caller starting a fresh
            # hold; every field below would otherwise make the immediate
            # dispatch_task refuse or mis-terminate the rejoined task:
            #   state          overflow-callback tasks arrive 'timed_out'
            #                  (and races can leave 'abandoned');
            #                  dispatch_task only takes 'pending'.
            #   ended_at / abandoned_at
            #                  stale terminal stamps of the ORIGINAL leg.
            #   hunt_exhausted_at/_reason
            #                  dispatch_task refuses outright when set.
            #   dial_attempts / unreachable_attempts / unreachable_since /
            #   candidates_empty_since
            #                  hunt-stop counters/clocks of the original
            #                  hold; the redeemed caller earned a fresh
            #                  hunt with fresh caps.
            #   caller_sid     _hunt_exhausted_reason's caller_gone check
            #                  and _stop_exhausted_hunt's overflow push
            #                  target the leg-of-record; the original leg
            #                  is terminal, so without repointing the very
            #                  first dispatch stamps caller_gone and the
            #                  caller holds in an empty conference forever.
            #                  redeemer_call_sid keeps the same value for
            #                  the bridge webhooks/audit.
            #   caller_redirected_at
            #                  redirect stamp of the original leg; stale, it
            #                  would mask a REAL hangup of the new leg.
            #   callback_requested
            #                  its only purpose is to stop the deliberate
            #                  post-request hangup from being booked as an
            #                  abandonment (_abandon_while_holding bails on
            #                  it). Left True it outlives that purpose: the
            #                  rejoined caller's hangup would strand the
            #                  task pending forever.
            vals = {
                'is_bridge': True,
                'callback_pin_redeemed_at': now,
                'state': 'pending',
                'ended_at': False,
                'abandoned_at': False,
                'hunt_exhausted_at': False,
                'hunt_exhausted_reason': False,
                'dial_attempts': 0,
                'unreachable_attempts': 0,
                'unreachable_since': False,
                'candidates_empty_since': False,
                'caller_redirected_at': False,
                'callback_requested': False,
            }
            if call_sid:
                vals['caller_sid'] = call_sid
                vals['redeemer_call_sid'] = call_sid
            task.write(vals)
            _logger.info(
                '[task] event=pin_redeemed task_id=%s', task.id)
            return task
        # Distinguish expired vs invalid for the caller-facing prompt.
        match = self.search([
            ('callback_pin', '=', pin),
            ('callback_number', '=', caller_number),
        ], limit=1)
        if match:
            _logger.info(
                '[task] event=pin_expired task_id=%s', match.id)
            return 'expired'
        _logger.warning(
            '[task] event=pin_invalid pin_digits=%s', len(pin or ''))
        return False

    # ------------------------------------------------------------------
    # Conference room naming + holding abandonment (standard voice path)
    # ------------------------------------------------------------------

    def _ensure_conference_name(self):
        """Establish ``conference_name`` if not already set and return it.

        Single source of truth for the per-task conference room name used by
        BOTH the inbound caller leg (queue.render) and every agent dial leg
        (dispatcher._dial_agent_standard). Setting it at caller-entry — before
        any agent is dialed — guarantees the caller and the agent join the
        SAME room (the fix for the dead-air bug: caller used to sit in an
        <Enqueue> Twilio Queue while the agent answered into an empty
        conference).

        Namespaced with the short DB UUID so a prod->staging restore on a
        SHARED Twilio account cannot collide once task ids overlap.
        """
        self.ensure_one()
        if self.conference_name:
            return self.conference_name
        from .log_utils import _get_db_uuid_short
        try:
            short = _get_db_uuid_short(self.env)
        except Exception:
            short = 'unknown'
        name = f'task-{short}-{self.id}'
        self.sudo().write({'conference_name': name})
        return name

    def _revoke_open_reservations(self):
        """Close every still-open reservation on this task as 'revoked'.

        Used when the caller abandons while holding: ringing/Reserved agents
        must stop and return to Ready. 'revoked' (not 'declined'/'timed_out')
        cancels the outstanding Twilio dial legs, returns the agent to Ready,
        and is NOT counted toward auto-Not-Ready. Re-dispatch is a no-op
        because the caller has set the task to a terminal state first.
        """
        self.ensure_one()
        # Iterate in ascending agent_id order. res._close takes
        # LOCK_NS(agent) per reservation, and reservation_ids iterates
        # 'offered_at desc' -- under ring_all that is an arbitrary agent
        # order, so two multi-reservation revokes over overlapping agent
        # sets could take the same locks in opposite orders. Sorting makes
        # the LOCK_NS acquisition order deterministic per the module
        # lock-ordering rule in models/agent.py.
        open_res = self.reservation_ids.filtered(
            lambda r: r.state in ('offered', 'accepted')
        ).sorted(key=lambda r: r.agent_id.id or 0)
        for res in open_res:
            try:
                with self.env.cr.savepoint():
                    res._close('revoked')
            except Exception:
                _logger.exception(
                    '[reservation] event=revoke_on_abandon_failed '
                    'reservation_id=%s task_id=%s', res.id, self.id)

    def _abandon_while_holding(self, reason='caller_left_conference'):
        """Mark a still-holding task abandoned (caller left before bridge).

        Mirrors the responsibility the legacy <Enqueue> ``on_action``
        (QueueResult=hangup) carried: a caller who hangs up while waiting is
        an abandonment. Only fires for pending/offered tasks (idempotent;
        an assigned/completed/terminal task is left untouched). ``short_abandon``
        is recomputed automatically from abandoned_at/entered_at, so the
        short-abandon SL exclusion is preserved without extra bookkeeping.
        """
        self.ensure_one()
        # Concurrency guard. On call-end TWO abandon signals fire as separate
        # HTTP requests near-simultaneously: the conference participant-leave
        # webhook (_handle_caller_conference_exit) and the caller-leg terminal
        # callstatus (channel.on_call_status backup). Both UPDATE the same
        # connect.task + connect.task.reservation rows under REPEATABLE READ ->
        # Postgres SerializationFailure -> 500. Take a transaction-scoped
        # advisory lock keyed on the TASK id FIRST, before any state read/write,
        # so the second caller blocks until the first commits, then re-reads
        # state='abandoned' and no-ops cleanly.
        #
        # TASK_LOCK_NS is a DISTINCT namespace from LOCK_NS (which keys on
        # agent.id): a task-id lock in LOCK_NS could collide with an agent-id
        # lock when task.id == agent.id. _revoke_open_reservations / res._close
        # re-take this same task lock (a same-transaction re-acquisition,
        # granted immediately) and then the per-agent LOCK_NS — the module
        # lock-ordering rule in models/agent.py (B-06) — so there is no
        # self-deadlock here.
        from .agent import TASK_LOCK_NS
        self.env.cr.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            (TASK_LOCK_NS, self.id),
        )
        # Re-read state under the lock: a concurrent abandon that committed
        # while we waited is invisible to our ORM cache from before the lock.
        self.invalidate_recordset(['state', 'callback_requested'])
        # A caller who successfully requested a callback (callback_requested)
        # also hangs up their holding leg — that is a deliberate exit, NOT an
        # abandonment. Bail so the callback is not corrupted to 'abandoned'
        # (which would also revoke its reservations and strand the callback).
        if self.state not in ('pending', 'offered') or self.callback_requested:
            return False
        now = fields.Datetime.now()
        # Terminal state FIRST so reservation revocation's re-dispatch no-ops
        # and a racing conference event sees a non-holding task.
        self.write({
            'state': 'abandoned',
            'abandoned_at': now,
            'ended_at': now,
        })
        # Land the abandon write before the savepoint-wrapped revocation below.
        # Since B-06, res._close serializes on TASK_LOCK_NS first, so sibling
        # closes of THIS task block on the lock above rather than racing this
        # write. But task-row writers that hold no task lock still exist
        # (_accept's atomic claim UPDATE, dispatcher offer bookkeeping);
        # flushing here keeps any such conflict a clean, retryable 40001
        # (propagating to the HTTP/job retry) instead of a 25P02 laundered at
        # the savepoint entry inside the revocation loop.
        self.env.flush_all()
        self._revoke_open_reservations()
        _logger.info(
            '[webhooks] event=caller_abandoned_holding task_id=%s '
            'queue_id=%s reason=%s', self.id, self.queue_id.id, reason)
        return True

    # ------------------------------------------------------------------
    # Agent-hunt bounding
    # ------------------------------------------------------------------
    def _hunt_exhausted_reason(self):
        """Return a reason string when the agent hunt must stop, else False.

        The dispatcher's redispatch cycle (reservation timeout -> task back
        to pending -> offer -> dial -> no answer -> timeout) has no natural
        terminator: a target that never answers — a deregistered SIP/client
        endpoint is the usual cause — is redialed at wire speed for as long
        as the caller leg stays up. This is the cap.

        Four independent stops, cheapest check first:

          max_attempts  queue.max_dial_attempts offers already made.
          endpoints_unreachable
                        queue.max_unreachable_attempts consecutive offers
                        whose agent leg died inside the grace window. This
                        is the stop that keeps the per-agent unreachable
                        cooldown (dispatcher._agents_in_unreachable_cooldown)
                        honest: the cooldown can empty a queue's candidate
                        set, and without a stop here the caller would simply
                        hold — silently, with nothing ringing — until
                        max_wait_time. Production queue 6 has a max_wait_time
                        of ~7 days, so "until max_wait_time" means forever.
                        Reaching this stop runs the queue's configured
                        overflow treatment, which is what the caller should
                        have been given on attempt three.
                        The same reason is also returned on the TIME cap
                        (queue.max_unreachable_hold_seconds, measured from
                        unreachable_since): the attempt cap is paced by
                        cooldown + sweep and resolves in 2-4 minutes with
                        the defaults, which is at or past the observed
                        abandonment point — a bounded hold that outlasts
                        the caller delivers overflow to nobody.

        A FIFTH stop, `no_candidates`, deliberately does NOT live here.
        It is evaluated only in dispatch_task's empty-candidate-set branch
        (see _candidate_drought_reason), because it must fire ONLY while
        the set is verifiably empty right now: this method also guards the
        offer path (_offer_reservation), where a stale
        candidates_empty_since clock would kill the task at the exact
        moment a recovered or newly-Ready agent was about to be offered
        it.
          max_duration  queue.max_wait_time elapsed since entered_at. The
                        same ceiling the caller-side overflow enforces, but
                        checked HERE too — the waitUrl re-poll that carries
                        the caller-side check only runs while the caller is
                        alone in the conference, so it cannot be the only
                        place the ceiling lives.
          caller_gone   the caller's own Twilio leg reached a terminal
                        status. Nothing left to bridge to; stop dialing.

        VOICE ONLY. Chat/SMS/email tasks generate no Twilio dial legs and no
        webhook storm, and they legitimately sit pending far longer than
        max_wait_time — capping them here would time out work that is simply
        waiting its turn.
        """
        self.ensure_one()
        if self.task_channel != 'voice':
            return False
        queue = self.queue_id
        max_attempts = queue.max_dial_attempts or 0
        if max_attempts > 0 and self.dial_attempts >= max_attempts:
            return 'max_attempts'
        max_unreachable = queue.max_unreachable_attempts or 0
        if (max_unreachable > 0
                and self.unreachable_attempts >= max_unreachable):
            return 'endpoints_unreachable'
        max_hold = queue.max_unreachable_hold_seconds or 0
        if max_hold > 0 and self.unreachable_since:
            held = (fields.Datetime.now()
                    - self.unreachable_since).total_seconds()
            if held >= max_hold:
                return 'endpoints_unreachable'
        if queue.max_wait_time and queue.max_wait_time > 0:
            # A rejoined PIN-redeemer keeps the immutable entered_at for
            # queue POSITION (fairness invariant I1 — that is the whole
            # promise of "rejoin at your saved position"), so the ceiling
            # must clock their NEW hold instead: measured from entered_at
            # a redeemed task can be born past the ceiling, get stopped
            # before a single dial, and loop overflow -> fresh PIN ->
            # instant overflow forever.
            base = self.entered_at
            if self.is_bridge and self.callback_pin_redeemed_at:
                base = self.callback_pin_redeemed_at
            if base:
                elapsed = (
                    fields.Datetime.now() - base).total_seconds()
                if elapsed >= queue.max_wait_time:
                    return 'max_duration'
        if self.caller_sid:
            caller_leg = self.env['connect.channel'].sudo().search(
                [('sid', '=', self.caller_sid)], limit=1)
            if caller_leg and caller_leg.status in CALL_END_STATUSES:
                return 'caller_gone'
        return False

    def _note_candidate_drought(self, has_candidates, capacity_dropped):
        """Maintain ``candidates_empty_since``, the dead-air clock.

        Called by the dispatcher at the end of every candidate-set
        construction. The clock runs only while the set is empty for a
        reason no amount of waiting-in-queue fixes: nobody assigned,
        nobody Ready, nobody skilled, or everyone in unreachable
        cooldown. An empty set where the CAPACITY filter dropped at least
        one agent is different — those agents are busy serving someone
        and will come back — so it clears the clock like a non-empty set
        does; that wait belongs to max_wait_time.

        Write-once semantics both ways (set only when unset, clear only
        when set) so the sweep re-examining a parked task once a minute
        does not churn the row.
        """
        self.ensure_one()
        if has_candidates or capacity_dropped:
            if self.candidates_empty_since:
                self.sudo().write({'candidates_empty_since': False})
        elif not self.candidates_empty_since:
            self.sudo().write(
                {'candidates_empty_since': fields.Datetime.now()})

    def _candidate_drought_reason(self):
        """Return 'no_candidates' when the dead-air clock has run out.

        This is the hunt stop for a task that has NEVER been offered
        (A-02): every other stop is gated on a counter that only advances
        after an offer is made, on max_wait_time, or on caller hangup, so
        a caller who arrives while the only candidate is already in
        unreachable-cooldown hits none of them — no dials, no overflow,
        no log storm, until max_wait_time (~7 days on production
        queue 6).

        Deliberately checked ONLY from dispatch_task's empty-set branch,
        never from _hunt_exhausted_reason: the stop must not be reachable
        from the offer path, where the set is by definition non-empty and
        the clock may simply not have been cleared yet. Firing requires
        the set to be empty right now AND to have been empty continuously
        for queue.zero_candidate_overflow_seconds — a set that empties
        for two seconds of cooldown or backoff never gets close.
        """
        self.ensure_one()
        if self.task_channel != 'voice':
            # Chat/SMS/email legitimately sit pending far longer than any
            # sane threshold — same exemption as _hunt_exhausted_reason.
            return False
        threshold = self.queue_id.zero_candidate_overflow_seconds or 0
        if threshold <= 0 or not self.candidates_empty_since:
            return False
        empty_for = (fields.Datetime.now()
                     - self.candidates_empty_since).total_seconds()
        if empty_for >= threshold:
            return 'no_candidates'
        return False

    def _stop_exhausted_hunt(self, reason):
        """Terminate a task whose agent hunt hit a cap. Idempotent.

        ``hunt_exhausted_at`` is the one-shot guard: the dispatcher checks it
        before re-offering, so the overflow action below runs exactly once
        even on the `callback` branch (which deliberately leaves the task in
        a non-terminal state for the callback cron to pick up).

        A caller who is already gone is an abandonment, not an overflow —
        route to the existing abandon path so the SL short-abandon
        bookkeeping and reservation revocation stay consistent.
        """
        self.ensure_one()
        if self.hunt_exhausted_at:
            return False
        self.sudo().write({
            'hunt_exhausted_at': fields.Datetime.now(),
            'hunt_exhausted_reason': reason,
        })
        _logger.warning(
            '[dispatcher] event=hunt_exhausted task_id=%s queue_id=%s '
            'reason=%s dial_attempts=%s caller_sid=%s',
            self.id, self.queue_id.id, reason, self.dial_attempts,
            self.caller_sid)
        if reason == 'caller_gone':
            self._abandon_while_holding(reason='hunt_exhausted_caller_gone')
            return True
        if self.task_channel == 'voice' and self.caller_sid:
            # Caller is still on the line — give them the queue's configured
            # overflow treatment (hangup message / voicemail / callback)
            # rather than silently dropping them.
            try:
                twiml = self.queue_id._handle_queue_overflow(self)
                self.queue_id._push_twiml_to_call(
                    self.caller_sid, twiml, self)
            except Exception:
                _logger.exception(
                    '[dispatcher] event=hunt_exhausted_overflow_failed '
                    'task_id=%s', self.id)
        if self.state in ('pending', 'offered'):
            # Non-voice tasks, and the `callback` overflow branch, do not set
            # a terminal state themselves. Stamp one so the task leaves the
            # pending pool; `callback` keeps its minted PIN, and a
            # redemption (verify_pin_and_rejoin) resets state to 'pending'
            # for a fresh hunt.
            self.sudo().write({
                'state': 'timed_out',
                'ended_at': fields.Datetime.now(),
            })
        self._revoke_open_reservations()
        return True

    # ------------------------------------------------------------------
    # Supervisor action buttons (form view)
    # ------------------------------------------------------------------

    def _supervisor_action_redirect(self, action):
        """Open a client-side action that calls the supervisor controller.

        The form-view button cannot itself perform a jsonrpc call to a
        controller — it returns a client action with the controller URL,
        and the OWL action handler does the rpc.
        """
        self.ensure_one()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'type': 'info',
                'title': _('Supervisor Action'),
                'message': _(
                    'Invoking %(action)s on task %(id)s. Use the '
                    '/connect_enqueue/supervisor/%(action)s jsonrpc '
                    'route from the OWL widget.',
                    action=action, id=self.id),
                'sticky': False,
            },
        }

    def action_supervisor_monitor(self):
        return self._supervisor_action_redirect('monitor')

    def action_supervisor_coach(self):
        return self._supervisor_action_redirect('coach')

    def action_supervisor_barge(self):
        return self._supervisor_action_redirect('barge')

    @api.model_create_multi
    def create(self, vals_list):
        """Create + immediately attempt task-push dispatch.

        The post-create dispatch is synchronous within the create
        transaction. If the creating transaction rolls back, the
        reservation rolls back too. The dispatcher's _offer_reservation
        is itself advisory-locked, so concurrent creates serialize on the
        chosen agent.

        Snapshot original_team_id from queue.team_id at create time.
        Explicit input is respected (tests / fixtures).
        """
        for vals in vals_list:
            if vals.get('original_team_id'):
                continue
            if vals.get('queue_id'):
                queue = self.env['connect.queue'].browse(vals['queue_id'])
                if queue.team_id:
                    vals['original_team_id'] = queue.team_id.id
        tasks = super().create(vals_list)
        Dispatcher = self.env['connect.dispatcher']
        for task in tasks:
            if task.state != 'pending':
                continue
            try:
                with self.env.cr.savepoint():
                    Dispatcher.dispatch_task(task)
            except Exception as exc:
                # A transient serialization conflict must NOT be swallowed —
                # the savepoint rolls the txn back to a clean point and we
                # re-raise so the framework retries the whole create. Any other
                # dispatch failure is logged and never aborts task creation;
                # the reservation reconciler will recover.
                reraise_if_concurrency_retry(exc)
                _logger.exception(
                    '[dispatcher] event=dispatch_error task_id=%s queue_id=%s',
                    task.id, task.queue_id.id)
        # A new task in any state changes dashboard counts (pending grows,
        # or assigned grows for direct-assign paths used in tests). Dedup
        # at the queue level — N creates in one transaction produce one
        # bus event.
        if tasks:
            self.env['connect.queue'].sudo()._notify_dashboard_changed()
        return tasks
