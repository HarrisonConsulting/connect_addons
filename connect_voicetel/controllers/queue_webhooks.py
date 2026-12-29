# -*- coding: utf-8 -*-
"""VoiceML webhooks of a caller held in a queue's room.

Each route checks the signature, turns the request into a carrier event and
hands it to the queue, which decides; the answer is the queue's program
rendered as VoiceML.
"""

import logging

from odoo.http import Controller, request, route

from odoo.addons.connect.models.queue.log_utils import sanitize_payload
from odoo.addons.connect.tools import carrier as neutral
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

from ..models.carrier import PROVIDER, VOICETEL_IGNORED_ROOM_EVENTS
from ..tools import canonical_call_params

_logger = logging.getLogger(__name__)

INVALID = '<Response><Say>Invalid VoiceTel request!</Say></Response>'
HOLD_FALLBACK = (neutral.Say('Please hold.'), neutral.Pause(10))


class VoiceTelQueueController(Controller):

    @staticmethod
    def _env():
        return request.env(user=request.env.ref('connect.user_connect_webhook').id)

    @staticmethod
    def _signed():
        return request.env['connect.carrier'].sudo().carrier_verify(
            PROVIDER, request.httprequest)

    @staticmethod
    def _render(env, program):
        body, _mimetype = env['connect.carrier'].carrier_render(PROVIDER, program)
        return body

    @route('/voicetel/webhook/queue/<int:q_id>/hold', methods=['POST'],
           type='http', auth='public', csrf=False)
    def queue_hold(self, q_id, **kw):
        """The room's waitUrl: the queue decides how the hold goes on."""
        if not self._signed():
            return INVALID
        env = self._env()
        params = canonical_call_params(kw)
        try:
            queue = env['connect.queue'].sudo().browse(q_id).exists()
            task = queue and queue._admit_inbound_task(
                params.get('CallSid'), params.get('From'), params.get('From'),
                provider=PROVIDER)
            if not task:
                return self._render(env, (neutral.Pause(10),))
            return self._render(env, queue.on_hold(PROVIDER, task, params))
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                'voicetel queue_hold failed for queue=%s CallSid=%s',
                q_id, params.get('CallSid'))
            return self._render(env, HOLD_FALLBACK)

    @route('/voicetel/webhook/queue/agent/<int:reservation_id>', methods=['POST'],
           type='http', auth='public', csrf=False)
    def agent_answer(self, reservation_id, **kw):
        """An offered agent answered: join the caller's room, or hang up
        when the caller is no longer holding for this agent."""
        if not self._signed():
            return INVALID
        env = self._env()
        leg_ref = canonical_call_params(kw).get('CallSid')
        try:
            reservation = env['connect.task.reservation'].sudo().browse(
                reservation_id).exists()
            return env['connect.carrier'].sudo()._voicetel_agent_answer(
                reservation, leg_ref)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                'voicetel agent_answer failed for reservation=%s CallSid=%s',
                reservation_id, leg_ref)
            return self._render(env, (neutral.Hangup(),))

    @route('/voicetel/webhook/queue/room_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def room_status(self, **kw):
        """The room's statusCallback: joins decide the winning agent, leaves
        and the room's end decide abandonment and the end of the call."""
        if not self._signed():
            return ''
        if (kw.get('StatusCallbackEvent') in VOICETEL_IGNORED_ROOM_EVENTS
                or not kw.get('FriendlyName')):
            return ''
        env = self._env()
        try:
            event = env['connect.carrier'].carrier_event(PROVIDER, kw)
            env['connect.task'].on_carrier_event(PROVIDER, event)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                'voicetel room_status failed kw=%s', sanitize_payload(kw))
        return ''

    @route('/voicetel/webhook/queue/supervisor_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def supervisor_status(self, **kw):
        """A supervisor's leg ended: the audit row closes."""
        if not self._signed():
            return ''
        env = self._env()
        try:
            event = env['connect.carrier'].carrier_event(
                PROVIDER, kw, kind='supervisor_left')
            env['connect.task'].on_carrier_event(PROVIDER, event)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                'voicetel supervisor_status failed kw=%s', sanitize_payload(kw))
        return ''
