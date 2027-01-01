# -*- coding: utf-8 -*-
"""VoiceTel's implementation of the queue and campaign carrier seam.

The caller is parked in a VoiceML Conference named for the task, and each
offered agent is dialled into that room by a REST call; the first agent leg
to join wins and the others are removed, the same shape the queue has on
every carrier. What VoiceTel has not yet shown on a live call stays turned
off: VOICETEL_PROVEN lists what is offered, and the system parameter
``connect_voicetel.carrier_proving`` opens more of what is implemented on a
database where a live proof is being run.
"""

import logging
import re
from xml.etree import ElementTree as ET

from voiceml.exceptions import ApiError
from voiceml.models import (
    CreateCallRequest, CreateParticipantRequest, UpdateCallRequest,
    UpdateParticipantRequest)
from voiceml.webhooks import SIGNATURE_HEADER, validate_request

from odoo import api, fields, models
from odoo.exceptions import UserError

from odoo.addons.connect.models.queue.carrier_events import HOLDING
from odoo.addons.connect.tools import carrier as neutral

from ..tools import canonical_call_params, signed_url

_logger = logging.getLogger(__name__)

PROVIDER = 'voicetel'

# Seconds VoiceTel has to answer when a caller is moved.
CALLER_MOVE_TIMEOUT = 5

# CallStatus to the carrier-neutral outcome. VoiceML spells some statuses
# two ways.
VOICETEL_OUTCOMES = {
    'in-progress': 'answered',
    'answered': 'answered',
    'completed': 'completed',
    'complete': 'completed',
    'busy': 'busy',
    'no-answer': 'no_answer',
    'failed': 'failed',
    'canceled': 'canceled',
    'cancelled': 'canceled',
}

# The spelling the channel ledger and the reservation close path read.
VOICETEL_STATUS_SPELLING = {'complete': 'completed', 'cancelled': 'canceled'}

# Conference StatusCallbackEvent, in both the short and the long form.
VOICETEL_ROOM_EVENTS = {
    'conference-start': 'room_started',
    'start': 'room_started',
    'conference-end': 'room_ended',
    'end': 'room_ended',
    'participant-join': 'participant_joined',
    'join': 'participant_joined',
    'participant-leave': 'participant_left',
    'leave': 'participant_left',
}

# Room events the queue does not act on.
VOICETEL_IGNORED_ROOM_EVENTS = frozenset((
    'mute', 'unmute', 'hold', 'unhold',
    'participant-mute', 'participant-unmute',
    'participant-hold', 'participant-unhold',
))

# What VoiceTel offers without a live proof on this database. Gather,
# Record and a bridged recording are what the module's call flows already
# render on live calls, and reading and redirecting a live leg is what its
# call controls already do.
VOICETEL_PROVEN = frozenset((
    'gather', 'voicemail', 'record_bridge', 'leg_state', 'redirect_leg',
))

PROVING_PARAM = 'connect_voicetel.carrier_proving'

RE_E164 = re.compile(r'^\+[1-9][0-9]{6,14}$')


def voicetel_status(raw):
    """`raw` CallStatus in the spelling the channel ledger uses."""
    return VOICETEL_STATUS_SPELLING.get(raw, raw)


def _el(parent, tag, text=None, **attrs):
    """Append `tag` to `parent`, keeping the attributes in the order given."""
    element = ET.SubElement(parent, tag)
    for name, value in attrs.items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = 'true' if value else 'false'
        element.set(name, str(value))
    if text is not None:
        element.text = str(text)
    return element


def _markup(response):
    return '<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(
        response, encoding='unicode')


class ConnectCarrier(models.AbstractModel):
    _inherit = 'connect.carrier'

    # ------------------------------------------------------------------
    # Capabilities
    # ------------------------------------------------------------------

    @api.model
    def _carrier_capabilities_narrow(self, provider, caps):
        caps = super()._carrier_capabilities_narrow(provider, caps)
        if provider != PROVIDER:
            return caps
        offered = VOICETEL_PROVEN | self._voicetel_proving()
        return {cap: on and cap in offered for cap, on in caps.items()}

    @api.model
    def _voicetel_proving(self):
        """The capabilities a live proof on this database has opened."""
        raw = self.env['ir.config_parameter'].sudo().get_param(PROVING_PARAM) or ''
        return frozenset(part.strip() for part in raw.split(',') if part.strip())

    @api.model
    def _carrier_features_voicetel(self):
        return ('park', 'gather', 'voicemail', 'record_bridge')

    # ------------------------------------------------------------------
    # Required of every carrier
    # ------------------------------------------------------------------

    @api.model
    def _carrier_verify_voicetel(self, httprequest):
        """True only when VoiceML signed this request; refuses when in doubt.

        VoiceML signs with X-Twilio-Signature keyed by the account API key,
        over the https URL as transmitted plus the POST form.
        """
        settings = self.env['connect.settings'].sudo()
        if not settings.get_param('voicetel_verify_requests'):
            _logger.critical(
                'SECURITY: VoiceTel webhook signature verification is '
                'disabled; rejecting the request.')
            return False
        api_key = settings.get_param('voicetel_api_key')
        if not api_key:
            _logger.critical(
                'SECURITY: VoiceTel webhook signature verification has no '
                'API key; rejecting the request.')
            return False
        signature = httprequest.headers.get(SIGNATURE_HEADER, '')
        if not signature:
            _logger.error('VoiceTel request carries no signature.')
            return False
        # The signature covers the URL, query string included, plus every
        # value of the POST form.
        form = httprequest.form if httprequest.method == 'POST' else None
        try:
            valid = validate_request(
                api_key, signed_url(httprequest.url), form, signature)
        except Exception:
            _logger.warning(
                '[carrier] event=voicetel_signature_unreadable', exc_info=True)
            return False
        if not valid:
            if httprequest.url.startswith('http:'):
                _logger.error('VoiceTel request is not valid; is HTTPS set up?')
            else:
                _logger.error('VoiceTel request is not valid!')
        return bool(valid)

    @api.model
    def _carrier_event_voicetel(self, params, kind=None):
        params = canonical_call_params(dict(params or {}))
        status = params.get('CallStatus')
        room_event = params.get('StatusCallbackEvent')
        if kind:
            pass
        elif room_event in VOICETEL_ROOM_EVENTS:
            kind = VOICETEL_ROOM_EVENTS[room_event]
        elif params.get('RecordingUrl'):
            kind = 'recording_ready'
        elif 'Digits' in params:
            kind = 'gather_result'
        elif params.get('Direction') == 'inbound' and status == 'ringing':
            kind = 'inbound'
        else:
            kind = 'caller_status'
        return neutral.CarrierEvent(
            kind=kind,
            leg_ref=params.get('CallSid') or None,
            parent_ref=params.get('ParentCallSid') or None,
            room_ref=params.get('ConferenceSid') or None,
            room_name=params.get('FriendlyName') or None,
            caller=params.get('From') or None,
            outcome=VOICETEL_OUTCOMES.get(status),
            digits=params.get('Digits'),
            params=params,
        )

    @api.model
    def _carrier_render_voicetel(self, program):
        response = ET.Element('Response')
        for verb in program:
            self._voicetel_render_verb(response, verb)
        return _markup(response), 'text/xml'

    @api.model
    def _voicetel_url(self, path):
        return self.env['connect.settings'].sudo().voicetel_webhook_url(path)

    @api.model
    def _voicetel_event_url(self, event):
        """The webhook a neutral event name reaches on VoiceTel.

        `hold:<id>` is queue <id>'s hold loop, `agent:<id>` is what the
        answered leg of reservation <id> does, `flow:<id>` is a choice in
        menu <id>, `agent_door:<id>` the check before extension <id>'s agent, `voicemail` files a recorded
        message on the caller's call, and every other name is a route under
        the queue webhook surface.
        """
        name, _sep, arg = event.partition(':')
        if name == 'hold' and arg:
            return self._voicetel_url('voicetel/webhook/queue/%s/hold' % arg)
        if name == 'agent' and arg:
            return self._voicetel_url('voicetel/webhook/queue/agent/%s' % arg)
        if name == 'flow' and arg:
            return self._voicetel_url('voicetel/webhook/callflow/%s/gather' % arg)
        if name == 'agent_door' and arg:
            return self._voicetel_url('voicetel/webhook/agent_door/%s' % arg)
        if name == 'voicemail':
            return self._voicetel_url('voicetel/webhook/vm_recordingstatus')
        return self._voicetel_url('voicetel/webhook/queue/%s' % name)

    @api.model
    def _voicetel_room_status_url(self):
        return self._voicetel_url('voicetel/webhook/queue/room_status')

    @api.model
    def _voicetel_render_verb(self, target, verb):
        if isinstance(verb, neutral.Say):
            _el(target, 'Say', verb.text, voice=verb.voice, language=verb.lang)
        elif isinstance(verb, neutral.Play):
            _el(target, 'Play', verb.url)
        elif isinstance(verb, neutral.Pause):
            _el(target, 'Pause', length=verb.seconds)
        elif isinstance(verb, neutral.Gather):
            gather = _el(target, 'Gather', action=self._voicetel_event_url(verb.event),
                         method='POST', numDigits=verb.digits, timeout=verb.timeout,
                         finishOnKey='#' if verb.digits > 1 else None,
                         input='dtmf speech' if verb.speech else None,
                         speechTimeout='auto' if verb.speech else None)
            for prompt in verb.prompts:
                self._voicetel_render_verb(gather, prompt)
        elif isinstance(verb, neutral.Record):
            _el(target, 'Record', maxLength=verb.max_seconds, finishOnKey='#',
                playBeep=True,
                recordingStatusCallback=self._voicetel_event_url(verb.event),
                recordingStatusCallbackMethod='POST')
        elif isinstance(verb, neutral.Park):
            dial = _el(target, 'Dial')
            _el(dial, 'Conference', verb.room,
                startConferenceOnEnter=False,
                endConferenceOnExit=verb.end_on_exit,
                beep=False,
                waitUrl=(self._voicetel_event_url(verb.wait_event)
                         if verb.wait_event else None),
                statusCallback=self._voicetel_room_status_url(),
                statusCallbackEvent='start end join leave',
                statusCallbackMethod='POST',
                record='record-from-start' if verb.record else None,
                recordingStatusCallback=(
                    self._voicetel_url('voicetel/webhook/recordingstatus')
                    if verb.record else None))
        elif isinstance(verb, neutral.Dial):
            dial = _el(target, 'Dial',
                       action=self._voicetel_event_url(verb.on_end) if verb.on_end else None,
                       method='POST' if verb.on_end else None,
                       callerId=verb.caller_id,
                       answerOnBridge=True,
                       record='record-from-answer' if verb.record else None,
                       recordingStatusCallback=(
                           self._voicetel_url('voicetel/webhook/recordingstatus')
                           if verb.record else None),
                       timeout=verb.timeout)
            for endpoint in verb.targets:
                if endpoint.startswith('client:'):
                    _el(dial, 'Client', endpoint.split(':', 1)[1])
                elif endpoint.startswith(('sip:', 'sips:')):
                    _el(dial, 'Sip', endpoint)
                else:
                    _el(dial, 'Number', endpoint)
        elif isinstance(verb, neutral.Redirect):
            if verb.event:
                _el(target, 'Redirect', self._voicetel_event_url(verb.event), method='POST')
            else:
                _el(target, 'Redirect')
        elif isinstance(verb, neutral.Leave):
            _el(target, 'Leave')
        elif isinstance(verb, neutral.Hangup):
            _el(target, 'Hangup')
        else:
            raise ValueError('VoiceTel cannot render %r' % (verb,))

    @api.model
    def _carrier_agent_targets_voicetel(self, connect_user):
        """The agent's SIP address on the tenant domain. The registrar rings
        every device registered with that credential, the browser phone
        among them."""
        if (connect_user.voicetel_sip_enabled and connect_user.voicetel_username
                and connect_user.voicetel_domain and connect_user.voicetel_uri):
            return ['sip:%s' % connect_user.voicetel_uri]
        return []

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @api.model
    def _voicetel_client(self, **options):
        return self.env['connect.settings'].sudo().get_voicetel_client(**options)

    @api.model
    def _voicetel_from_number(self, task=None):
        """The number an agent or supervisor leg presents: the caller's own
        when it is a valid E.164 number, else the default caller ID."""
        number = task.caller_number if task else None
        if number and RE_E164.match(number):
            return number
        return self.env['connect.voicetel.outgoing_callerid'].sudo().search(
            [('is_default', '=', True)], limit=1).number or False

    @api.model
    def _voicetel_agent_markup(self, task):
        """The document an offered agent's leg runs: join the task's room.

        The agent starts the room and joins audible; the caller's leg ends
        the room when it leaves, and the winner's hangup ends it through the
        agent leg's status callback.
        """
        queue = task.queue_id
        response = ET.Element('Response')
        record = bool(queue.record_calls)
        dial = _el(response, 'Dial',
                   record='record-from-answer' if record else None,
                   recordingStatusCallback=(
                       self._voicetel_url('voicetel/webhook/recordingstatus')
                       if record else None),
                   recordingStatusCallbackMethod='POST' if record else None)
        _el(dial, 'Conference', task._ensure_conference_name(),
            startConferenceOnEnter=True,
            endConferenceOnExit=False,
            beep=False,
            statusCallback=self._voicetel_room_status_url(),
            statusCallbackEvent='start end join leave',
            statusCallbackMethod='POST')
        _el(response, 'Hangup')
        return _markup(response)

    @api.model
    def _voicetel_agent_answer(self, reservation, leg_ref):
        """The document `leg_ref`, the answered leg of `reservation`, runs.

        A room is addressed by name, and joining a name whose room has ended
        opens an empty one. So the leg joins only while its offer is open and
        the caller still holds, or when it asks again as the leg that won
        the call; any other answer hangs up.
        """
        task = reservation.task_id
        offered = (reservation.state == 'offered' and task.state in HOLDING
                   and not task.callback_requested)
        if offered or self._voicetel_is_winning_leg(task, reservation, leg_ref):
            return self._voicetel_agent_markup(task)
        _logger.info(
            '[reservation] event=late_answer_ended reservation_id=%s '
            'reservation_state=%s task_id=%s task_state=%s',
            reservation.id, reservation.state, task.id, task.state)
        body, _mimetype = self.carrier_render(PROVIDER, (neutral.Hangup(),))
        return body

    @api.model
    def _voicetel_is_winning_leg(self, task, reservation, leg_ref):
        """True when `leg_ref` is the leg connected to the task's caller."""
        return bool(leg_ref and task.state == 'assigned'
                    and reservation.state == 'accepted'
                    and reservation.agent_call_sid == leg_ref)

    @api.model
    def _voicetel_end_leg(self, client, sid):
        """End leg `sid`: `completed` ends an answered leg and `canceled` a
        ringing one. False when VoiceTel refuses both."""
        for status in ('completed', 'canceled'):
            try:
                client.calls.update(sid, UpdateCallRequest(Status=status))
                return True
            except Exception as error:
                _logger.info(
                    '[carrier] event=voicetel_leg_end_failed sid=%s status=%s '
                    'error=%s', sid, status, type(error).__name__)
        return False

    @api.model
    def _voicetel_after_commit(self, act):
        """Run `act(client)` once this transaction commits.

        The queue's locks are released by then, so a slow carrier holds up no
        other event of the call, and a rolled-back transaction sends nothing.
        `act` must not use the database or raise.
        """
        try:
            client = self._voicetel_client()
        except Exception as error:
            _logger.warning(
                '[carrier] event=voicetel_client_unavailable error=%s',
                type(error).__name__)
            return
        self.env.cr.postcommit.add(lambda: act(client))

    @api.model
    def _voicetel_end_agent_legs(self, channels):
        """End connected agent legs whose caller is gone, after commit.

        The caller's exit normally ends the room and the leg with it, so a
        refusal here usually means the leg is already over.
        """
        sids = channels.mapped('sid')
        if not sids:
            return

        def end_legs(client):
            for sid in sids:
                ended = self._voicetel_end_leg(client, sid)
                _logger.info(
                    '[reservation] event=agent_leg_of_gone_caller sid=%s ended=%s',
                    sid, ended)
        self._voicetel_after_commit(end_legs)

    @api.model
    def _voicetel_end_room(self, task):
        """End the task's room after commit, so a caller is not left alone in it."""
        task_id, room = task.id, task.conference_sid
        if not room:
            return

        def end_room(client):
            try:
                client.conferences.end(room)
            except Exception as error:
                _logger.warning(
                    '[carrier] event=voicetel_room_end_failed task_id=%s '
                    'room=%s error=%s', task_id, room, type(error).__name__)
        self._voicetel_after_commit(end_room)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    @api.model
    def _carrier_hold_loop_voicetel(self, task, decision, program, params):
        """The queue's hold program, asking the queue's hold loop again
        where it asks for the same document again."""
        again = neutral.Redirect(event='hold:%d' % task.queue_id.id)
        return tuple(
            again if isinstance(verb, neutral.Redirect) and verb.event is None
            else verb
            for verb in program)

    @api.model
    def _carrier_offer_leg_voicetel(self, reservation):
        """Ring the agent with a REST call that asks, once answered, whether
        to join the task's room."""
        task = reservation.task_id
        connect_user = reservation.agent_id.connect_user_id
        if not connect_user:
            _logger.warning(
                '[dispatcher] event=dial_skip reservation_id=%s '
                'reason=no_connect_user', reservation.id)
            return False
        targets = self.carrier_agent_targets(PROVIDER, connect_user)
        if not targets:
            _logger.warning(
                '[dispatcher] event=dial_skip reservation_id=%s '
                'reason=no_voicetel_endpoint', reservation.id)
            return False
        from_number = self._voicetel_from_number(task)
        if not from_number:
            _logger.warning(
                '[dispatcher] event=dial_skip reservation_id=%s '
                'reason=no_caller_id', reservation.id)
            return False
        try:
            client = self._voicetel_client()
        except Exception:
            _logger.exception(
                '[dispatcher] event=client_unavailable reservation_id=%s',
                reservation.id)
            return False
        markup, _mimetype = self.carrier_render(
            PROVIDER, (neutral.Redirect(event='agent:%d' % reservation.id),))
        status_url = self._voicetel_url('voicetel/webhook/callstatus')
        timeout = task.queue_id.reservation_timeout_seconds or None
        first_sid = None
        for to in targets:
            try:
                call = client.calls.create(CreateCallRequest(
                    To=to,
                    From=from_number,
                    Twiml=markup,
                    Timeout=timeout,
                    StatusCallback=status_url,
                    StatusCallbackMethod='POST',
                    StatusCallbackEvent=['initiated', 'answered', 'completed'],
                ))
            except Exception:
                _logger.exception(
                    '[dispatcher] event=dial_create_failed reservation_id=%s',
                    reservation.id)
                continue
            first_sid = first_sid or call.sid
            self.env['connect.channel'].sudo().create({
                'sid': call.sid,
                'parent_sid': task.caller_sid,
                'called_pbx_user': connect_user.id,
                'is_queue_agent_dial': True,
                'queue_entry_id': task.id,
                'reservation_id': reservation.id,
            })
        if first_sid:
            reservation.write({'agent_call_sid': first_sid})
        return bool(first_sid)

    @api.model
    def _carrier_cancel_leg_voicetel(self, reservation, channels):
        """End each live agent leg, ringing or answered, after commit."""
        reservation_id, sids = reservation.id, channels.mapped('sid')

        def end_legs(client):
            for sid in sids:
                if not self._voicetel_end_leg(client, sid):
                    _logger.warning(
                        '[reservation] event=cancel_leg_failed reservation_id=%s '
                        'sid=%s', reservation_id, sid)

        self._voicetel_after_commit(end_legs)

    @api.model
    def _carrier_bridge_winner_voicetel(self, task, leg_ref, room_ref):
        """Make the winning agent's leg audible in the room."""
        self._voicetel_client().conferences.update_participant(
            room_ref or task.conference_sid, leg_ref,
            UpdateParticipantRequest(Muted=False))

    @api.model
    def _carrier_drop_loser_voicetel(self, task, leg_ref, room_ref):
        """Remove a losing agent's leg. Agent legs never end the room on
        exit, so removing one leaves the caller and the winner bridged."""
        self._voicetel_client().conferences.kick_participant(
            room_ref or task.conference_sid, leg_ref)

    @api.model
    def _carrier_leg_state_voicetel(self, leg_ref):
        """The neutral outcome of leg `leg_ref`, or None while it is live."""
        return VOICETEL_OUTCOMES.get(self._voicetel_client().calls.get(leg_ref).status)

    @api.model
    def _carrier_redirect_leg_voicetel(self, task, purpose, program):
        """Move the caller's leg out of the room onto `program`.

        A program that ends recording ends the call too, so a caller who
        leaves a message is hung up rather than asked again. The request is
        made once within CALLER_MOVE_TIMEOUT, so the answer to the caller's
        hold request is not late. None when VoiceTel's answer is unknown.
        """
        program = tuple(program)
        if program and isinstance(program[-1], neutral.Record):
            program += (neutral.Hangup(),)
        if not task.caller_sid:
            _logger.warning(
                '[webhooks] event=caller_redirect_no_sid task_id=%s', task.id)
            return False
        body, _mimetype = self.carrier_render(PROVIDER, program)
        task.sudo().write({'caller_redirected_at': fields.Datetime.now()})
        client = self._voicetel_client(timeout=CALLER_MOVE_TIMEOUT, max_retries=0)
        try:
            client.calls.update(
                task.caller_sid, UpdateCallRequest(Twiml=body))
        except Exception as error:
            refused = isinstance(error, ApiError) and 400 <= error.status_code < 500
            _logger.exception(
                '[webhooks] event=caller_redirect_failed sid=%s task_id=%s '
                'refused=%s', task.caller_sid, task.id, refused)
            return False if refused else None
        _logger.info(
            '[webhooks] event=caller_redirected sid=%s task_id=%s purpose=%s',
            task.caller_sid, task.id, purpose)
        return True

    @api.model
    def _voicetel_add_supervisor(self, task, supervisor, muted):
        """Bring the supervisor into the task's room; returns the leg."""
        connect_user = supervisor.connect_user_id
        if not connect_user:
            raise UserError(
                'Supervisor agent has no Connect user; set up a VoiceTel '
                'SIP phone first.')
        if not task.conference_sid:
            raise UserError(
                'Task %s has no active conference (state=%s).' % (task.id, task.state))
        targets = self.carrier_agent_targets(PROVIDER, connect_user)
        if not targets:
            raise UserError('The supervisor has no VoiceTel phone to ring.')
        from_number = self._voicetel_from_number()
        if not from_number:
            raise UserError('No default VoiceTel caller ID is configured.')
        participant = self._voicetel_client().conferences.create_participant(
            task.conference_sid, CreateParticipantRequest(
                From=from_number,
                To=targets[0],
                Label='supervisor',
                Muted=muted,
                EndConferenceOnExit=False,
                StatusCallback=self._voicetel_url(
                    'voicetel/webhook/queue/supervisor_status'),
                StatusCallbackMethod='POST',
                StatusCallbackEvent=['completed'],
            ))
        return getattr(participant, 'call_sid', None) or getattr(participant, 'sid', None)

    @api.model
    def _carrier_supervise_listen_voicetel(self, task, supervisor):
        return self._voicetel_add_supervisor(task, supervisor, muted=True)

    @api.model
    def _carrier_supervise_barge_voicetel(self, task, supervisor):
        return self._voicetel_add_supervisor(task, supervisor, muted=False)

    @api.model
    def _carrier_unsupervise_voicetel(self, task, leg_ref):
        self._voicetel_client().conferences.kick_participant(
            task.conference_sid, leg_ref)
