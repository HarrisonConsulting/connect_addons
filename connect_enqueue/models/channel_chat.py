# -*- coding: utf-8 -*-
"""connect.channel.handler.chat — Twilio Conversations chat channel.

Offer: add the agent as a Conversation participant + bus-emit so the
agent's chat panel shows the incoming chat. Accept fires from
`controllers/conversations.py` on the first agent message. Close
removes the agent participant.

Supervisor primitives:
    monitor — add supervisor as Conversation participant with custom
              attribute `role=monitor` (UI hides the participant from the
              customer view; see `static/src/components/phone/chat_panel`).
    coach   — open a side-channel direct message Conversation between
              supervisor and agent (separate Conversation SID).
    barge   — add supervisor as full participant (visible to customer).

Channel isolation invariant: every external call (Twilio HTTP) is wrapped
so an outage surfaces as a structured `event=channel_error` log + falsy
return; the dispatcher's wrapper keeps voice dispatch alive.
"""

import json
import logging

from odoo import _, fields, models

try:
    from twilio.base import exceptions as twilio_exceptions
except Exception:  # pragma: no cover — twilio SDK should always be present
    class _TwilioExc:
        class TwilioRestException(Exception):
            status = None
            code = None
    twilio_exceptions = _TwilioExc()

_logger = logging.getLogger(__name__)


class ConnectChannelHandlerChat(models.AbstractModel):
    _name = 'connect.channel.handler.chat'
    _inherit = 'connect.channel.handler'
    _description = 'Web Chat Channel Handler (Twilio Conversations)'

    # ------------------------------------------------------------------
    # Twilio client helper — wrapped so channel isolation holds when the
    # Conversations service is misconfigured.
    # ------------------------------------------------------------------

    def _twilio_client(self):
        return self.env['connect.settings'].sudo().get_client()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def offer(self, reservation):
        """Add the agent participant + bus-emit `reservation_offered`.

        When Twilio responds with 429 (rate-limit) or other
        TwilioRestException, log a structured WARNING and close the
        reservation as ``timed_out`` so the dispatcher re-attempts on
        the next eligible agent rather than retrying endlessly.
        """
        task = reservation.task_id
        conv_sid = task.twilio_conversation_sid
        if not conv_sid:
            _logger.error(
                '[channel:chat] event=channel_error task_id=%s '
                'reason=no_conversation_sid', task.id)
            return False
        identity = f'agent-{reservation.agent_id.id}'
        try:
            client = self._twilio_client()
            client.conversations.v1.conversations(conv_sid).participants.create(
                identity=identity,
                attributes=json.dumps({'role': 'agent'}),
            )
        except twilio_exceptions.TwilioRestException as e:
            status = getattr(e, 'status', None)
            code = getattr(e, 'code', None)
            _logger.warning(
                '[channel:chat] event=channel_error task_id=%s '
                'reason=participant_create_twilio_rest status=%s code=%s',
                task.id, status, code)
            self._record_channel_error(task, reservation,
                                       f'chat participant_create twilio_rest '
                                       f'status={status} code={code}')
            try:
                reservation._close('timed_out')
            except Exception:
                _logger.exception(
                    '[channel:chat] event=close_after_429_failed '
                    'reservation_id=%s', reservation.id)
            return False
        except Exception as exc:
            _logger.exception(
                '[channel:chat] event=channel_error task_id=%s '
                'reason=participant_create_failed', task.id)
            self._record_channel_error(task, reservation,
                                       f'chat participant_create '
                                       f'failed: {exc!s}')
            return False
        _logger.info(
            '[channel:chat] event=channel_offer channel=chat '
            'task_id=%s agent_id=%s handler_class=%s',
            task.id, reservation.agent_id.id, self._name)
        # reservation._emit_reservation_bus is already called by the
        # dispatcher's _offer_reservation — skip double-emit here.
        return True

    def accept(self, reservation):
        """Accept fires when the first message from the agent appears
        on the conversation (controller hook). This wraps the reservation
        accept primitive.
        """
        return reservation._accept()

    def close(self, reservation, outcome):
        """Close = remove agent participant (best-effort) + close the
        reservation. Keeps the Conversation itself open if the customer is
        still talking; only a `state_updated` webhook closes the convo.
        """
        task = reservation.task_id
        identity = f'agent-{reservation.agent_id.id}'
        if task.twilio_conversation_sid:
            try:
                client = self._twilio_client()
                participants = client.conversations.v1.conversations(
                    task.twilio_conversation_sid).participants.list()
                for p in participants:
                    if p.identity == identity:
                        client.conversations.v1.conversations(
                            task.twilio_conversation_sid
                        ).participants(p.sid).delete()
                        break
            except Exception as exc:
                _logger.exception(
                    '[channel:chat] event=channel_error task_id=%s '
                    'reason=participant_remove_failed', task.id)
                self._record_channel_error(
                    task, reservation,
                    f'chat participant_remove failed: {exc!s}')
        return reservation._close(outcome)

    def get_supported_actions(self, task, reservation=None):
        if reservation and reservation.state == 'closed':
            return []
        return [
            self._make_action('resolve', _('Mark Resolved'), 'primary'),
        ]

    # ------------------------------------------------------------------
    # Supervisor primitives
    # ------------------------------------------------------------------

    def monitor(self, task, supervisor):
        """Add supervisor as silent participant; UI hides via attribute."""
        if not task.twilio_conversation_sid:
            _logger.error(
                '[channel:chat] event=channel_error task_id=%s '
                'reason=no_conversation_sid action=monitor', task.id)
            return False
        try:
            client = self._twilio_client()
            client.conversations.v1.conversations(
                task.twilio_conversation_sid).participants.create(
                identity=f'supervisor-{supervisor.id}',
                attributes=json.dumps({'role': 'monitor'}),
            )
        except Exception as exc:
            _logger.exception(
                '[channel:chat] event=channel_error task_id=%s '
                'reason=monitor_failed', task.id)
            self._record_channel_error(task, None,
                                       f'chat monitor failed: {exc!s}')
            return False
        _logger.info(
            '[channel:chat] event=supervisor_join task_id=%s '
            'supervisor_id=%s mode=monitor', task.id, supervisor.id)
        return True

    def coach(self, task, supervisor):
        """Coach via side-channel direct message Conversation.

        Open a separate Conversation between supervisor and agent only;
        the customer-facing Conversation is untouched.

        Persist the side Conversation SID on the open
        ``connect.supervisor.audit`` row so ``close_open_audit`` can
        delete the side conversation when the supervisor leg ends.
        Without this, the side conversation lingers indefinitely.
        """
        try:
            client = self._twilio_client()
            side = client.conversations.v1.conversations.create(
                friendly_name=f'coach-task-{task.id}-sup-{supervisor.id}',
                attributes=json.dumps({
                    'role': 'coach',
                    'task_id': task.id,
                    'supervisor_id': supervisor.id,
                }),
            )
            agent = task.assigned_agent_id
            if agent:
                client.conversations.v1.conversations(side.sid).participants.create(
                    identity=f'agent-{agent.id}')
            client.conversations.v1.conversations(side.sid).participants.create(
                identity=f'supervisor-{supervisor.id}')
        except twilio_exceptions.TwilioRestException as e:
            status = getattr(e, 'status', None)
            code = getattr(e, 'code', None)
            _logger.warning(
                '[channel:chat] event=channel_error task_id=%s '
                'reason=coach_twilio_rest status=%s code=%s',
                task.id, status, code)
            self._record_channel_error(
                task, None,
                f'chat coach twilio_rest status={status} code={code}')
            return False
        except Exception as exc:
            _logger.exception(
                '[channel:chat] event=channel_error task_id=%s '
                'reason=coach_failed', task.id)
            self._record_channel_error(task, None,
                                       f'chat coach failed: {exc!s}')
            return False
        # Bind side_sid to the most recent open audit row for this
        # (supervisor, task, coach) tuple; the supervisor controller
        # created it just before invoking us.
        try:
            audit = self.env['connect.supervisor.audit'].sudo().search([
                ('supervisor_id', '=', supervisor.id),
                ('task_id', '=', task.id),
                ('action', '=', 'coach'),
                ('ended_at', '=', False),
            ], order='started_at desc', limit=1)
            if audit:
                audit.write({'side_conversation_sid': side.sid})
        except Exception:
            _logger.exception(
                '[channel:chat] event=audit_side_bind_failed task_id=%s',
                task.id)
        _logger.info(
            '[channel:chat] event=supervisor_join task_id=%s '
            'supervisor_id=%s mode=coach side_sid=%s',
            task.id, supervisor.id, side.sid)
        return True

    def barge(self, task, supervisor):
        """Add supervisor as full visible participant."""
        if not task.twilio_conversation_sid:
            _logger.error(
                '[channel:chat] event=channel_error task_id=%s '
                'reason=no_conversation_sid action=barge', task.id)
            return False
        try:
            client = self._twilio_client()
            client.conversations.v1.conversations(
                task.twilio_conversation_sid).participants.create(
                identity=f'supervisor-{supervisor.id}',
                attributes=json.dumps({'role': 'barge'}),
            )
        except Exception as exc:
            _logger.exception(
                '[channel:chat] event=channel_error task_id=%s '
                'reason=barge_failed', task.id)
            self._record_channel_error(task, None,
                                       f'chat barge failed: {exc!s}')
            return False
        _logger.info(
            '[channel:chat] event=supervisor_join task_id=%s '
            'supervisor_id=%s mode=barge', task.id, supervisor.id)
        return True
