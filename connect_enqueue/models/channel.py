# -*- coding: utf-8 -*-


import logging

from odoo.addons.connect.models.settings import debug
from odoo.addons.connect_pbx.tools import reraise_if_concurrency_retry

from odoo import models, api, fields

logger = logging.getLogger(__name__)


class Channel(models.Model):
    _inherit = 'connect.channel'

    # The Many2one is repointed to connect.task; the field name is kept as
    # `queue_entry_id` for ORM-level backwards compatibility with downstream
    # callers in this module.
    queue_entry_id = fields.Many2one(
        'connect.task',
        string='Task',
        help='Task this channel belongs to.',
        ondelete='set null', index=True)
    is_queue_agent_dial = fields.Boolean(
        'Queue Agent Dial',
        default=False,
        help='True if this channel is an outbound dial to an agent for a queue'
    )
    reservation_id = fields.Many2one(
        'connect.task.reservation',
        string='Reservation',
        ondelete='set null', index=True,
        help='The reservation this agent-dial leg belongs to. A single '
             'reservation may have several legs (one per enabled endpoint, '
             'e.g. sip + client). Lets the answer/accept and leg-cancel '
             'paths resolve the reservation from ANY of its legs, not just '
             'the first SID stored on the reservation.',
    )

    @api.model
    def on_call_status(self, params):
        channel = self.search([('sid', '=', params['CallSid'])], limit=1)
        call_status = params.get('CallStatus')

        if channel:
            # Update attempt outcome for queue agent dials
            if channel.queue_entry_id and channel.is_queue_agent_dial:
                self.env['connect.queue.attempt'].update_from_twilio_status(
                    channel,
                    call_status,
                    params.get('ErrorCode'),
                    params.get('ErrorMessage')
                )

            # Check if this is a queue call being bridged (agent answered).
            # This is the canonical Talking writer for all Twilio call
            # answers (queue-driven and otherwise). Keep bridge bookkeeping
            # here.
            if params.get('DequeingCallSid'):
                agent_channel = self.search([('sid', '=', params['DequeingCallSid'])], limit=1)
                # The search may return empty when a stale DequeingCallSid
                # references a Twilio leg whose channel record was already
                # removed; guard the write explicitly.
                if agent_channel:
                    agent_channel.write({
                        'parent_channel': channel.id,
                        'parent_sid': params['DequeingCallSid'],
                    })
                    debug(self, 'Agent channel %s updated.' % agent_channel.id)

                # Invariant I7: reservation acceptance is the only path to
                # Talking. Find the offered reservation by (agent,
                # agent_call_sid) and call _accept(). _accept transitions
                # the agent to Talking via _apply_transition.
                if channel.queue_entry_id and agent_channel:
                    # Get the agent from the channel (the user we called)
                    agent = agent_channel.called_pbx_user
                    if agent:
                        debug(self, 'Task %s connected to agent %s',
                              channel.queue_entry_id.id, agent.name)
                        connect_agent = self.env['connect.agent'].sudo().search(
                            [('connect_user_id', '=', agent.id)], limit=1)
                        accepted = False
                        if connect_agent:
                            res = self.env['connect.task.reservation'].sudo().search([
                                ('agent_id', '=', connect_agent.id),
                                ('state', '=', 'offered'),
                                ('agent_call_sid', '=', params['DequeingCallSid']),
                            ], limit=1)
                            if res:
                                try:
                                    res._accept()
                                    accepted = True
                                except Exception as exc:
                                    # A swallowed SerializationFailure here
                                    # leaves the txn aborted, and _accept is
                                    # the ONLY path to Talking (invariant I7),
                                    # so the accept would be lost outright:
                                    # the `accepted = False` fallback below
                                    # (_set_agent_activity) runs on the
                                    # poisoned txn, hits 25P02 on its first
                                    # read, and swallows THAT in its own
                                    # `except Exception` — leaving an agent
                                    # who really answered sitting on an
                                    # 'offered' reservation until it times
                                    # out. Re-raise so callstatus_webhook
                                    # rolls back and replays the whole
                                    # webhook. The fallback still runs
                                    # normally for its real cases: no
                                    # reservation found, or a genuine
                                    # (non-concurrency) _accept failure.
                                    reraise_if_concurrency_retry(exc)
                                    logger.exception(
                                        '[reservation] event=accept_failed '
                                        'reservation_id=%s', res.id)
                        if not accepted:
                            # No reservation found — drive the agent state
                            # machine directly as a fallback.
                            self._set_agent_activity(agent, 'activity_talking',
                                                     source='dispatch')

            # Agent-dial leg terminal handling. ACW-on-completion is owned
            # by _close_reservation_for_agent_leg (it knows whether the
            # reservation was accepted), so it is NOT duplicated here.
            terminal = ('completed', 'busy', 'failed', 'no-answer',
                        'canceled')
            if call_status in terminal:
                self._close_reservation_for_agent_leg(channel, call_status)

        # Caller-leg terminal status — abandon any in-flight reservation.
        # The bridge_caller_status webhook handles the bridge path; this
        # branch covers the standard per-task-conference path where the
        # caller hangs up after the agent has accepted.
        if channel and call_status in ('completed', 'failed', 'busy',
                                       'no-answer', 'canceled'):
            self._close_reservation_for_caller_leg(channel.sid)

        return super().on_call_status(params)

    def _close_reservation_for_agent_leg(self, channel, call_status):
        """Resolve an agent-dial leg's terminal status to a reservation close.

        A reservation may hold several legs (sip + client). The leg linkage
        is ``connect.channel.reservation_id`` (set at dial time); we fall
        back to an ``agent_call_sid`` match for any legacy leg created
        before the linkage existed.

        Multi-leg rules:

          - state=accepted: the call is connected. Only the ANSWERED leg
            (``reservation.agent_call_sid``, pinned at accept) closes it —
            a canceled/ended redundant endpoint of the SAME reservation is
            ignored, so it cannot abandon a live call.
              * completed  → completed (success); agent pushed to ACW.
              * otherwise  → abandoned (connected leg dropped pre-completion).
          - state=offered: nobody accepted yet. Close ONLY when this is the
            last live leg (all siblings already terminal); otherwise wait —
            the other endpoint may still ring or answer.
              * no-answer/failed inside the grace window → unreachable
              * no-answer/failed after it → timed_out (rang out)
              * canceled/busy/completed → declined
        """
        terminal = ('completed', 'busy', 'failed', 'no-answer', 'canceled')
        res = channel.reservation_id
        if not res and channel.sid:
            res = self.env['connect.task.reservation'].sudo().search([
                ('agent_call_sid', '=', channel.sid),
                ('state', 'in', ('offered', 'accepted')),
            ], limit=1)
        if not res or res.state not in ('offered', 'accepted'):
            return

        if res.state == 'accepted':
            # Only the connected (answered) leg matters here.
            if res.agent_call_sid and channel.sid != res.agent_call_sid:
                return
            outcome = ('completed' if call_status == 'completed'
                       else 'abandoned')
        else:
            # Offered: defer until this is the last live leg.
            other_live = self.search_count([
                ('reservation_id', '=', res.id),
                ('is_queue_agent_dial', '=', True),
                ('sid', '!=', channel.sid),
                ('status', 'not in', list(terminal)),
            ])
            if other_live:
                return
            if call_status in ('no-answer', 'failed'):
                outcome = self._agent_leg_failure_outcome(res)
            else:
                outcome = 'declined'

        try:
            # _close centralizes the connected-call teardown: on an accepted
            # close it finalizes the task and wraps the agent Talking -> ACW.
            # Do not also call _set_agent_activity(activity_acw) here — _close
            # is the single source of truth for that transition.
            res._close(outcome)
        except Exception as exc:
            # This was the redial-storm site. `_close` flushes early
            # so a concurrent update surfaces here as a retryable
            # SerializationFailure (see reraise_if_concurrency_retry's
            # docstring in connect/tools.py). Swallowing it left the
            # reservation stuck 'offered' and the dispatcher re-offered the
            # same agent roughly once a second. Let it propagate to
            # callstatus_webhook's retry loop instead.
            reraise_if_concurrency_retry(exc)
            logger.exception(
                '[reservation] event=close_on_agent_leg_failed '
                'reservation_id=%s call_status=%s',
                res.id, call_status)
            return

    @api.model
    def _agent_leg_failure_outcome(self, res):
        """Split a never-connected agent leg out of ``timed_out``.

        Twilio reports both "the endpoint rang for the full offer and nobody
        picked up" and "the endpoint does not exist / is not registered" as
        ``no-answer`` or ``failed``. Recording them identically made 77% of
        production's 7,226 ``timed_out`` reservations in 14 days close in
        under five seconds against a 30s configured
        ``reservation_timeout_seconds`` — mean time open 2.9s. Those are not
        timeouts, and treating them as such both corrupted the timeout
        counters and hid the fact that the dispatcher was redialing a dead
        endpoint once a second (F-02).

        The rule, deliberately conservative:

          - the offer's ``timeout_at`` has actually elapsed  -> ``timed_out``
          - it died inside ``queue.unreachable_grace_seconds`` of being
            offered                                          -> ``unreachable``
          - anything in between                              -> ``timed_out``

        so the only rows that move are the ones the evidence is about. A
        grace of 0 disables the split entirely and restores the previous
        single-outcome behaviour.
        """
        grace = 0
        queue = res.task_id.queue_id if res.task_id else None
        if queue:
            grace = queue.unreachable_grace_seconds or 0
        if grace <= 0 or not res.offered_at:
            return 'timed_out'
        now = fields.Datetime.now()
        if res.timeout_at and now >= res.timeout_at:
            return 'timed_out'
        open_seconds = (now - res.offered_at).total_seconds()
        return 'unreachable' if open_seconds < grace else 'timed_out'

    def _close_reservation_for_caller_leg(self, caller_sid):
        """Caller-leg terminal status — the caller's leg ended, so the
        task is over however far it got. Two outcomes:

          - an ACCEPTED reservation (an agent had answered; the caller ended
            a CONNECTED call) -> close it 'completed'. This is a HANDLED
            call, NOT an abandon. Via reservation._close's connected-call
            teardown the task is finalized and the agent is wrapped
            Talking -> ACW, exactly as the agent-hangup-first path does.
          - anything else (pending, or offered and nobody answered) ->
            task._abandon_while_holding, which takes the TASK terminal first
            and then revokes EVERY open reservation.

        Taking the task terminal is the load-bearing part. Closing only
        ``current_reservation_id`` left the task sitting in 'offered' with
        its siblings still live: under ring_all the peers time out, and a
        timed_out close re-dispatches the task, which re-offers and re-dials
        agents for a caller who hung up minutes ago. That is the "it keeps
        ringing and the only fix is dragging the task to Abandoned" symptom.
        _abandon_while_holding writes the terminal state BEFORE revoking, so
        every redispatch on the way out no-ops.

        The agent leg may still be alive (still ringing the softphone);
        'revoked' cancels those Twilio legs.
        """
        task = self.env['connect.task'].sudo().search([
            ('caller_sid', '=', caller_sid),
            ('state', 'in', ('pending', 'offered', 'assigned')),
        ], limit=1)
        if not task:
            return
        res = task.current_reservation_id
        if res and res.state == 'accepted':
            try:
                res._close('completed')
            except Exception as exc:
                # Same reasoning as the agent-leg close: this is the
                # connected-call teardown (it finalizes the task and wraps
                # the agent Talking -> ACW). Swallowing a concurrency error
                # leaves the reservation 'accepted' and the task 'assigned'
                # forever, which is the state _finalize_connected_call
                # exists to prevent. Reached only from on_call_status, i.e.
                # only from callstatus_webhook, which retries.
                reraise_if_concurrency_retry(exc)
                logger.exception(
                    '[reservation] event=close_on_caller_leg_failed '
                    'reservation_id=%s caller_sid=%s', res.id, caller_sid)
            return
        # A caller who successfully requested a callback also hangs up their
        # holding leg; that is a deliberate exit, not an abandon.
        if task.callback_requested:
            return
        try:
            task._abandon_while_holding('caller_leg_terminal')
        except Exception as exc:
            # F-04 lands here as DeadlockDetected (40P01), not 40001:
            # _abandon_while_holding takes the TASK advisory lock and writes
            # the task row, then _revoke_open_reservations wants per-AGENT
            # advisory locks, while a concurrent _close holds the agent lock
            # and wants the task row. Swallowing it leaves the task
            # non-terminal with live reservations — the "keeps ringing after
            # the caller hung up" symptom the docstring above describes.
            # callstatus_webhook retries the whole PG_CONCURRENCY set (not
            # just 40001) precisely so this one is recoverable; the real
            # ordering fix is designed in design-lock-ordering.md.
            reraise_if_concurrency_retry(exc)
            logger.exception(
                '[reservation] event=abandon_on_caller_leg_failed '
                'task_id=%s caller_sid=%s', task.id, caller_sid)

    def _set_agent_activity(self, connect_user, xmlid, source='dispatch'):
        """Best-effort transition the connect.agent for a connect.user.

        Silent no-op when:
          - the user has no registered connect.agent
          - the activity ref is not yet loaded

        ACW (requires_reason) transitions go through _apply_transition with
        allow_no_reason=True. The operator is forced to pick a disposition
        via the softphone widget before exiting wrap-up; the entry itself
        does not block on the reason. This keeps a single code path
        (_apply_transition) responsible for the lock, dual-write, postcommit
        bus emit, and timeout job scheduling.
        """
        if not connect_user:
            return
        try:
            agent = self.env['connect.agent'].sudo().search(
                [('connect_user_id', '=', connect_user.id)], limit=1)
            if not agent:
                return
            activity = self.env.ref(
                f'connect_enqueue.{xmlid}', raise_if_not_found=False)
            if not activity:
                return
            agent._apply_transition(
                activity.id, source=source,
                allow_no_reason=activity.requires_reason)
        except Exception as exc:
            # "Best-effort" above means the three documented no-ops (no
            # connect_user, no registered agent, activity ref not loaded) —
            # it does NOT mean "run on a poisoned transaction". This method
            # has exactly one caller (on_call_status's not-accepted
            # fallback), so the only thing a re-raise can reach is
            # callstatus_webhook's retry loop; Twilio still sees a 200
            # either way, because that controller converts an exhausted
            # retry into an empty <Response/>. Genuine (non-concurrency)
            # transition failures stay best-effort and are logged below.
            reraise_if_concurrency_retry(exc)
            logger.exception(
                'Failed to drive agent state machine for user=%s xmlid=%s',
                connect_user.id, xmlid)
