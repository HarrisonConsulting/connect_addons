# -*- coding: utf-8 -*-

import logging

from odoo import api, models

from odoo.addons.connect.models.settings import debug
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

logger = logging.getLogger(__name__)


class Channel(models.Model):
    """A Twilio call-status callback drives the queue's agent and caller legs."""
    _inherit = 'connect.channel'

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
