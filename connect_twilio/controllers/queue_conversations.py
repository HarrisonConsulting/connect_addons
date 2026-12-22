# -*- coding: utf-8 -*-
"""Twilio Conversations webhook controller — chat + sms channels.

Three jsonrpc-incompatible (signature-checked, form-encoded body) routes:
    /connect_enqueue/conversations/incoming      — new conversation
    /connect_enqueue/conversations/message_added — new message in convo
    /connect_enqueue/conversations/state_updated — convo closed

These routes mirror the voice webhook pattern in `webhooks.py`:
auth='public' but Twilio signature verification is mandatory; the
verify call lives on `connect.settings`.
"""

import json
import logging

from odoo import _, fields, http
from odoo.http import request

from odoo.addons.connect_twilio.controllers.twilio_webhooks import ConnectTwilioController
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry
from odoo.addons.connect.controllers.queue_agent import caller_owns_task
from odoo.addons.connect.models.queue.log_utils import sanitize_payload

_logger = logging.getLogger(__name__)


class ConnectConversationsController(http.Controller):

    # ------------------------------------------------------------------
    # Signature verification
    # ------------------------------------------------------------------

    def _verify_twilio(self, kw):
        """Delegate signature verification to the core connect.controller.

        Precedent: /workspace/HarrisonConsulting/connect_addons/connect/
        controllers/twilio_webhooks.py:18 — ``check_signature(data,
        region=True)`` is the single source of truth for Twilio HMAC
        verification.

        Conversations webhooks are signed with the ACCOUNT auth token,
        not the regional voice token. Pass ``region=False`` so we look
        up the right secret. Precedent: connect_addons core passes
        ``region=False`` for non-voice webhooks (twilio_webhooks.py:213).
        Returns True on success; False on failure.
        """
        try:
            return ConnectTwilioController.check_signature()
        except Exception as exc:
            # These http routes dispatch under service.model.retrying;
            # transient PG concurrency errors must propagate for the replay
            # (see connect.tools.concurrency.reraise_if_concurrency_retry).
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[conversations] event=channel_error '
                'reason=signature_verify_raised')
            return False

    def _resolve_queue(self, channel, address):
        """Pick the queue this conversation belongs to.

        Strategy: queue.task_channel == channel AND queue.inbound_address
        matches the SMS number / chat widget identifier. Falls back to
        the first queue with that channel when address routing yields
        nothing.
        """
        Queue = request.env['connect.queue'].sudo()
        if address:
            q = Queue.search([
                ('task_channel', '=', channel),
                ('inbound_address', '=', address),
            ], limit=1)
            if q:
                return q
        return Queue.search([('task_channel', '=', channel)], limit=1)

    # ------------------------------------------------------------------
    # /incoming
    # ------------------------------------------------------------------

    @staticmethod
    def _classify_channel(kw, author):
        """Determine the channel from the webhook payload.

        Twilio Conversations payloads carry per-participant
        ``MessagingBinding.Type`` (``sms`` / ``whatsapp`` / ``chat``)
        and an ``Author`` whose prefix is ``whatsapp:+...`` for
        WhatsApp. We branch on:

          1. Explicit ``Source``/``MessagingBinding.Type`` field if Twilio
             includes it on the webhook.
          2. ``whatsapp:`` prefix on Author -> classify as 'chat'
             (WhatsApp is folded into chat; separate routing is deferred).
          3. ``+`` prefix on Author -> SMS.
          4. Anything else -> chat.

        Returning a channel that has no registered queue causes the
        caller to log + return 200 so Twilio doesn't retry.
        """
        source = (kw.get('Source')
                  or kw.get('MessagingBinding.Type')
                  or '').lower()
        if source in ('sms', 'whatsapp', 'chat'):
            # WhatsApp is folded into chat; split routing is deferred.
            return 'sms' if source == 'sms' else 'chat'
        if author.startswith('whatsapp:'):
            return 'chat'  # WhatsApp folds into chat.
        if author.startswith('+'):
            return 'sms'
        return 'chat'

    @http.route('/connect_enqueue/conversations/incoming',
                type='http', auth='connect_twilio_account', csrf=False, methods=['POST'])
    def conversations_incoming(self, **kw):
        """New Twilio Conversation — create a connect.task on it.

        Twilio sends ConversationSid + MessagingServiceSid + Author
        (customer identity). We map Author to caller_number (SMS) or
        chat user identifier and create the task.

        B9: dispatch_task fires synchronously inside ``connect.task.create``,
        so by the time this route returns, the task has either an
        offered reservation OR has logged ``no_candidates`` — there is
        no async window during which a follow-on ``message_added`` could
        miss the offered reservation.

        B10: webhook routes are ``auth='public'``; every env access uses
        ``.sudo()`` so the anonymous user can read/write the affected
        models.
        """
        if not self._verify_twilio(kw):
            return request.make_response('signature', status=403)

        conv_sid = kw.get('ConversationSid')
        author = kw.get('Author') or kw.get('From') or ''
        # Resolve channel via the explicit Source field with WhatsApp/
        # SMS/chat fallbacks.
        channel = self._classify_channel(kw, author)
        # Inbound address resolution: SMS uses the Messaging Service / To
        # number; chat uses widget identifier. Best-effort.
        address = kw.get('To') or kw.get('MessagingServiceSid')

        queue = self._resolve_queue(channel, address)
        if not queue:
            # Sanitize the payload before logging.
            _logger.warning(
                '[conversations] event=channel_error '
                'reason=no_queue channel=%s payload=%s',
                channel, sanitize_payload(
                    {'address': address, 'conv_sid': conv_sid,
                     'author': author}))
            return request.make_response('no_queue', status=200)

        Task = request.env['connect.task'].sudo()
        # Idempotent: same ConversationSid is a no-op.
        existing = Task.search(
            [('twilio_conversation_sid', '=', conv_sid)], limit=1)
        if existing:
            _logger.debug(
                '[conversations] event=convo_state task_id=%s from=none '
                'to=open reason=duplicate_incoming', existing.id)
            return request.make_response('ok', status=200)

        try:
            now = fields.Datetime.now()
            tool = request.env['connect.tool'].sudo().search(
                [('adapter', '=', 'twilio')], order='id', limit=1)
            task = Task.create({
                'queue_id': queue.id,
                'tool_id': tool.id,
                'caller_number': author,
                'caller_sid': conv_sid,
                'twilio_conversation_sid': conv_sid,
                'last_activity_at': now,
                'payload': {
                    'channel': channel,
                    'inbound_address': address or '',
                },
            })
            request.env['connect.conversation.session'].sudo().create({
                'task_id': task.id,
                'twilio_conversation_sid': conv_sid,
                'customer_identity': author,
                'state': 'open',
                'started_at': now,
                'last_activity_at': now,
            })
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[conversations] event=channel_error '
                'reason=task_create_failed channel=%s payload=%s',
                channel, sanitize_payload(
                    {'conv_sid': conv_sid, 'author': author}))
            return request.make_response('error', status=500)

        _logger.info(
            '[conversations] event=convo_state task_id=%s from=none '
            'to=open channel=%s queue_id=%s',
            task.id, channel, queue.id)
        return request.make_response('ok', status=200)

    # ------------------------------------------------------------------
    # /message_added
    # ------------------------------------------------------------------

    @http.route('/connect_enqueue/conversations/message_added',
                type='http', auth='connect_twilio_account', csrf=False, methods=['POST'])
    def conversations_message_added(self, **kw):
        """A new message appeared in a Conversation.

        Updates last_activity_at + message_count; if from agent and
        reservation in offered state, transitions to accepted.

        When a message arrives on a closed session, log a structured WARNING;
        the operator can choose to re-open via creating a new connect.task
        referring back to the original Conversation. The webhook does not
        auto-resurrect closed sessions because that would mask a stuck agent
        close.

        Agent participants are identified by attribute ``role=agent`` (set
        when the chat handler created the participant) rather than guessing
        from the Author string. Falls back to the legacy ``agent-<id>``
        prefix when the participant attribute is unreachable.

        B9: dispatcher.dispatch_task is synchronous from connect.task.create
        (cr.postcommit-free); when this route fires AFTER the task is
        created, ``current_reservation_id`` is already populated. If a
        message is received before the task exists yet (out-of-order
        webhook), the lookup fails and we 200-OK to avoid Twilio retries.

        B10: ``.sudo()`` on every env access — webhook is ``auth='public'``.
        """
        if not self._verify_twilio(kw):
            return request.make_response('signature', status=403)

        conv_sid = kw.get('ConversationSid')
        author = kw.get('Author') or ''
        participant_sid = kw.get('ParticipantSid') or ''
        Session = request.env['connect.conversation.session'].sudo()
        session = Session.search(
            [('twilio_conversation_sid', '=', conv_sid)], limit=1)
        if not session:
            _logger.debug(
                '[conversations] event=channel_error '
                'reason=no_session payload=%s',
                sanitize_payload({'conv_sid': conv_sid}))
            return request.make_response('ok', status=200)

        now = fields.Datetime.now()
        task = session.task_id
        is_closed = session.state == 'closed'

        # Re-opening a closed session is operator policy. Log
        # WARNING and decline — the message is preserved on Twilio's
        # side and the customer will see the agent's most recent close.
        if is_closed:
            _logger.warning(
                '[conversations] event=convo_state task_id=%s from=closed '
                'to=closed reason=message_after_close payload=%s',
                task.id, sanitize_payload({'author': author[:32]}))
            return request.make_response('ok', status=200)

        # DB write on every message: message_count always bumps;
        # last_activity_at always advances.
        try:
            session.write({
                'last_activity_at': now,
                'message_count': (session.message_count or 0) + 1,
            })
            task.write({'last_activity_at': now})
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[conversations] event=channel_error '
                'reason=session_update_failed task_id=%s payload=%s',
                task.id, sanitize_payload({'conv_sid': conv_sid}))

        # Detect agent message via participant attributes. Fall back
        # to identity prefix when the attribute lookup fails.
        is_agent_message = self._is_agent_author(
            conv_sid, participant_sid, author)
        if is_agent_message and task.current_reservation_id:
            res = task.current_reservation_id
            if res.state == 'offered':
                try:
                    handler = request.env[
                        'connect.dispatcher'].sudo()._get_handler(
                            task.task_channel)
                    if handler is not False:
                        handler.accept(res)
                except Exception as exc:
                    # accept takes the same agent/task locks as the voice
                    # path — a concurrency conflict must be replayed, not
                    # dropped as a never-accepted reservation.
                    reraise_if_concurrency_retry(exc)
                    _logger.exception(
                        '[conversations] event=channel_error '
                        'reason=accept_failed reservation_id=%s', res.id)
        _logger.debug(
            '[conversations] event=convo_state task_id=%s from=%s '
            'to=active author=%s', task.id, task.state, author[:32])
        return request.make_response('ok', status=200)

    def _is_agent_author(self, conv_sid, participant_sid, author):
        """Best-effort detect agent participants via Twilio attributes.

        We try to fetch the participant attributes (set to
        ``{'role': 'agent'}`` when the chat handler added them); if any
        Twilio call fails OR the attribute is absent, we fall back to
        the identity prefix ``agent-`` set by ``channel_chat.offer``.
        """
        if author and author.startswith('agent-'):
            return True
        if not (conv_sid and participant_sid):
            return False
        try:
            client = request.env[
                'connect.settings'].sudo().get_client()
            participant = client.conversations.v1.conversations(
                conv_sid).participants(participant_sid).fetch()
            attrs = getattr(participant, 'attributes', None)
            if attrs:
                try:
                    parsed = (json.loads(attrs)
                              if isinstance(attrs, str) else attrs)
                except Exception:
                    parsed = {}
                if (parsed or {}).get('role') == 'agent':
                    return True
        except Exception:
            _logger.debug(
                '[conversations] event=participant_lookup_failed '
                'conv_sid=%s', conv_sid)
        return False

    # ------------------------------------------------------------------
    # /state_updated
    # ------------------------------------------------------------------

    @http.route('/connect_enqueue/conversations/state_updated',
                type='http', auth='connect_twilio_account', csrf=False, methods=['POST'])
    def conversations_state_updated(self, **kw):
        """Conversation state changed — typically `closed`.

        Closes the linked reservation as completed.

        B10: ``.sudo()`` on every env access — webhook is ``auth='public'``.
        S16: webhook payload sanitized in every log line.
        """
        if not self._verify_twilio(kw):
            return request.make_response('signature', status=403)

        conv_sid = kw.get('ConversationSid')
        new_state = (kw.get('State') or '').lower()
        Session = request.env['connect.conversation.session'].sudo()
        session = Session.search(
            [('twilio_conversation_sid', '=', conv_sid)], limit=1)
        if not session:
            return request.make_response('ok', status=200)

        if new_state in ('closed', 'inactive'):
            now = fields.Datetime.now()
            from_state = session.state
            if session.state != 'closed':
                session.write({'state': 'closed', 'ended_at': now})
            task = session.task_id
            res = task.current_reservation_id
            if res and res.state in ('offered', 'accepted'):
                try:
                    handler = request.env[
                        'connect.dispatcher'].sudo()._get_handler(
                            task.task_channel)
                    if handler is not False:
                        handler.close(res, 'completed')
                except Exception as exc:
                    # Same deadlock class as the voice close path (F-04);
                    # swallowed, the reservation strands open forever.
                    reraise_if_concurrency_retry(exc)
                    _logger.exception(
                        '[conversations] event=channel_error '
                        'reason=close_failed reservation_id=%s payload=%s',
                        res.id, sanitize_payload(
                            {'conv_sid': conv_sid, 'new_state': new_state}))
            _logger.info(
                '[conversations] event=convo_state task_id=%s from=%s '
                'to=closed', task.id, from_state)
        return request.make_response('ok', status=200)

    # ------------------------------------------------------------------
    # Agent-facing surface — S10 / S11 — chat panel sessions + resolve
    # ------------------------------------------------------------------

    @http.route('/connect/queue/chat/sessions',
                type='jsonrpc', auth='user')
    def chat_sessions(self):
        """Return open chat/sms sessions for the current agent.

        Drives the OWL ChatPanel's initial load — without this route the
        agent's panel was empty until a bus event arrived.
        """
        agent = request.env['connect.agent'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1)
        if not agent:
            return {'sessions': []}
        # Find offered/accepted reservations on chat or sms channels.
        Res = request.env['connect.task.reservation'].sudo()
        reservations = Res.search([
            ('agent_id', '=', agent.id),
            ('state', 'in', ('offered', 'accepted')),
            ('channel', 'in', ('chat', 'sms')),
        ])
        sessions = []
        for r in reservations:
            t = r.task_id
            sessions.append({
                'reservation_id': r.id,
                'task_id': t.id,
                'channel': t.task_channel,
                'state': r.state,
                'caller_number': t.caller_number or '',
                'last_activity_at': (
                    t.last_activity_at.isoformat()
                    if t.last_activity_at else None),
            })
        return {'sessions': sessions}

    @http.route('/connect/queue/chat/resolve',
                type='jsonrpc', auth='user')
    def chat_resolve(self, session_id=None, task_id=None):
        """Agent clicks 'Mark Resolved' — close the chat reservation.

        Accepts either ``session_id`` (connect.conversation.session row)
        or ``task_id``. Either resolves to the same close.
        """
        Disp = request.env['connect.dispatcher'].sudo()
        task = None
        if session_id:
            session = request.env[
                'connect.conversation.session'].sudo().browse(int(session_id))
            if session.exists():
                task = session.task_id
        elif task_id:
            task = request.env['connect.task'].sudo().browse(int(task_id))
            if not task.exists():
                task = None
        if not task:
            return {'success': False, 'error': 'task_not_found'}
        if not caller_owns_task(task):
            return {'success': False, 'error': 'forbidden'}
        if task.task_channel not in ('chat', 'sms'):
            return {'success': False, 'error': 'wrong_channel'}
        res = task.current_reservation_id
        if not res or res.state == 'closed':
            return {'success': True, 'noop': True}
        try:
            handler = Disp._get_handler(task.task_channel)
            if handler is not False:
                handler.close(res, 'completed')
        except Exception:
            _logger.exception(
                '[conversations] event=channel_error '
                'reason=resolve_failed task_id=%s', task.id)
            return {'success': False, 'error': 'internal'}
        _logger.info(
            '[conversations] event=convo_resolved task_id=%s reservation_id=%s',
            task.id, res.id)
        return {'success': True}
