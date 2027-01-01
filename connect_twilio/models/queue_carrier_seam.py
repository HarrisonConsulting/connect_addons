# -*- coding: utf-8 -*-
"""Twilio's implementation of the queue and campaign carrier seam."""

import logging
from dataclasses import dataclass
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

from twilio.base.exceptions import TwilioRestException

from odoo import SUPERUSER_ID, api, models

from odoo.addons.connect.models.queue.task import HOLDING
from odoo.addons.connect.tools import carrier as neutral

from .twilio_api import RETRY

_logger = logging.getLogger(__name__)

# Twilio CallStatus to the carrier-neutral outcome.
TWILIO_OUTCOMES = {
    'in-progress': 'answered',
    'answered': 'answered',
    'completed': 'completed',
    'busy': 'busy',
    'no-answer': 'no_answer',
    'failed': 'failed',
    'canceled': 'canceled',
}

# Conference StatusCallbackEvent to the neutral event kind.
TWILIO_CONFERENCE_EVENTS = {
    'conference-start': 'room_started',
    'conference-end': 'room_ended',
    'participant-join': 'participant_joined',
    'participant-leave': 'participant_left',
}


@dataclass(frozen=True)
class TwimlMarkup:
    """TwiML written by hand, such as a Client Wait App's, played inline in
    the document being rendered. Its bare ``<Redirect/>`` asks for that
    document again."""
    markup: str


# Twilio AnsweredBy to the neutral answerer.
def _answered_by(raw):
    if not raw:
        return None
    if raw.startswith('machine_') or raw == 'fax':
        return 'machine'
    return 'human' if raw == 'human' else 'unknown'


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


class ConnectCarrier(models.AbstractModel):
    _inherit = 'connect.carrier'

    # ------------------------------------------------------------------
    # Required of every carrier
    # ------------------------------------------------------------------

    @api.model
    def _carrier_verify_twilio(self, httprequest):
        """True only when Twilio signed this request; refuses when in doubt."""
        try:
            return bool(self.env['connect.settings'].sudo()._validate_twilio_request(
                httprequest, httprequest.form.to_dict()))
        except Exception:
            _logger.warning('[carrier] event=twilio_signature_unreadable', exc_info=True)
            return False

    @api.model
    def _carrier_event_twilio(self, params, kind=None):
        params = dict(params or {})
        status = params.get('CallStatus')
        conference_event = params.get('StatusCallbackEvent')
        if kind:
            pass
        elif conference_event in TWILIO_CONFERENCE_EVENTS:
            kind = TWILIO_CONFERENCE_EVENTS[conference_event]
        elif params.get('AnsweredBy'):
            kind = 'amd_result'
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
            outcome=TWILIO_OUTCOMES.get(status),
            digits=params.get('Digits'),
            answered_by=_answered_by(params.get('AnsweredBy')),
            params=params,
        )

    @api.model
    def _carrier_render_twilio(self, program):
        response = ET.Element('Response')
        for verb in program:
            self._twilio_render_verb(response, verb)
        return ('<?xml version="1.0" encoding="UTF-8"?>'
                + ET.tostring(response, encoding='unicode')), 'text/xml'

    @api.model
    def _twilio_event_url(self, event):
        """The webhook a neutral event name reaches on Twilio.

        `hold:<id>` is queue <id>'s conference waitUrl, `callback_choice:<id>`
        the callback offer's answer and `voicemail` files a recorded message
        on the caller's call. Every other name is a route under the queue
        webhook surface.
        """
        queue = self.env['connect.queue']
        name, _sep, arg = event.partition(':')
        if name == 'hold' and arg:
            return queue._bridge_url('%s/render_wait_app' % arg)
        if name == 'callback_choice':
            return queue._bridge_url('request_callback')
        if name == 'voicemail':
            api_url = self.env['connect.settings'].sudo().get_param('api_url') or ''
            return urljoin(api_url, 'twilio/webhook/vm_recordingstatus#' + RETRY.lstrip('&'))
        return queue._bridge_url(event)

    @api.model
    def _twilio_render_verb(self, target, verb):
        queue = self.env['connect.queue']
        if isinstance(verb, neutral.Say):
            _el(target, 'Say', verb.text, voice=verb.voice, language=verb.lang)
        elif isinstance(verb, neutral.Play):
            _el(target, 'Play', verb.url)
        elif isinstance(verb, neutral.Pause):
            _el(target, 'Pause', length=verb.seconds)
        elif isinstance(verb, neutral.Gather):
            gather = _el(target, 'Gather', action=self._twilio_event_url(verb.event),
                         method='POST', numDigits=verb.digits, timeout=verb.timeout,
                         finishOnKey='#' if verb.digits > 1 else None,
                         input='dtmf speech' if verb.speech else None,
                         speechTimeout='auto' if verb.speech else None)
            for prompt in verb.prompts:
                self._twilio_render_verb(gather, prompt)
        elif isinstance(verb, neutral.Record):
            _el(target, 'Record', finishOnKey='#', maxLength=verb.max_seconds,
                playBeep=True,
                recordingStatusCallback=self._twilio_event_url(verb.event),
                recordingStatusCallbackMethod='POST')
        elif isinstance(verb, neutral.Park):
            dial = _el(target, 'Dial')
            wait_url = self._twilio_event_url(verb.wait_event) if verb.wait_event else None
            _el(dial, 'Conference', verb.room,
                startConferenceOnEnter=False,
                endConferenceOnExit=verb.end_on_exit,
                beep=False,
                waitUrl=wait_url,
                waitMethod='POST' if wait_url else None,
                statusCallback=queue._conf_status_url(),
                statusCallbackEvent='start end join leave',
                statusCallbackMethod='POST',
                record='record-from-start' if verb.record else None)
        elif isinstance(verb, neutral.Dial):
            dial = _el(target, 'Dial',
                       action=self._twilio_event_url(verb.on_end) if verb.on_end else None,
                       callerId=verb.caller_id,
                       method='POST' if verb.on_end else None,
                       record='record-from-answer' if verb.record else None,
                       timeout=verb.timeout)
            for endpoint in verb.targets:
                if endpoint.startswith('client:'):
                    _el(dial, 'Client', endpoint.split(':', 1)[1])
                elif endpoint.startswith('sip:'):
                    _el(dial, 'Sip', endpoint)
                else:
                    _el(dial, 'Number', endpoint)
        elif isinstance(verb, neutral.Redirect):
            if verb.event:
                _el(target, 'Redirect', self._twilio_event_url(verb.event), method='POST')
            else:
                _el(target, 'Redirect')
        elif isinstance(verb, neutral.Leave):
            _el(target, 'Leave')
        elif isinstance(verb, neutral.Hangup):
            _el(target, 'Hangup')
        elif isinstance(verb, TwimlMarkup):
            root = ET.fromstring(verb.markup.encode())
            target.extend(list(root) if root.tag == 'Response' else [root])
        else:
            raise ValueError('Twilio cannot render %r' % (verb,))

    @api.model
    def _carrier_agent_targets_twilio(self, connect_user):
        """The agent's SIP endpoint first, then the browser phone."""
        targets = []
        if connect_user.sip_enabled:
            targets.append(f'sip:{connect_user.uri}')
        if connect_user.client_enabled:
            targets.append(f'client:{connect_user.uri}')
        return targets

    # ------------------------------------------------------------------
    # Features and actions
    # ------------------------------------------------------------------

    @api.model
    def _carrier_features_twilio(self):
        return ('park', 'gather', 'voicemail', 'record_bridge', 'amd', 'chat',
                'campaign_gather')

    @api.model
    def _carrier_hold_loop_twilio(self, task, decision, program, params):
        """The queue's hold program, or its Client Wait App inline for a
        caller who keeps holding in the task's own room.

        The app plays inside the waitUrl document, so its closing bare
        ``<Redirect/>`` asks the queue again and the queue goes on deciding
        overflow and the callback offer.
        """
        queue = task.queue_id.sudo()
        if decision == 'hold' and queue.wait_app and not task.is_bridge:
            return (TwimlMarkup(queue.wait_app.render(dict(params or {}))),)
        return program

    @api.model
    def _carrier_offer_leg_twilio(self, reservation):
        dispatcher = self.env['connect.dispatcher']
        if reservation.task_id.is_bridge:
            return dispatcher._dial_agent_for_bridge(reservation)
        return dispatcher._dial_agent_standard(reservation)

    @api.model
    def _carrier_end_leg_twilio(self, leg_ref):
        """`completed` ends an answered leg, and Twilio refuses it on a
        ringing one, which `canceled` ends."""
        leg = self.env['connect.settings'].get_client().calls(leg_ref)
        try:
            leg.update(status='completed')
        except Exception:
            leg.update(status='canceled')

    @api.model
    def _carrier_cancel_leg_twilio(self, reservation, channels):
        """End each live agent leg once this transaction commits.

        The queue's locks are released by then, so a slow carrier holds up no
        other event of the call, and a rolled-back transaction ends no leg.
        The requests run on a cursor of their own, because the client reads
        the database and the committed one takes no more work.
        """
        registry, reservation_id = self.env.registry, reservation.id
        sids = channels.mapped('sid')

        def end_legs():
            try:
                with registry.cursor() as cr:
                    env = api.Environment(cr, SUPERUSER_ID, {})
                    env['connect.carrier']._twilio_end_legs(reservation_id, sids)
            except Exception:
                _logger.exception(
                    '[reservation] event=cancel_legs_failed reservation_id=%s',
                    reservation_id)
        self.env.cr.postcommit.add(end_legs)

    @api.model
    def _twilio_end_legs(self, reservation_id, sids):
        """End each leg: `canceled` ends one still ringing. Twilio refuses it
        on an answered leg, or leaves that leg in progress, and `completed`
        ends it.

        An answered leg may already be in the room, which it ends on leaving.
        While the task still has a caller there, the leg is first made to
        leave the room open; one that cannot be stays, and is dropped when its
        join is reported.
        """
        client = self.env['connect.settings'].get_client()
        task = self.env['connect.task.reservation'].browse(reservation_id).task_id
        room_in_use = task.state in HOLDING + ('assigned',)
        for sid in sids:
            try:
                if client.calls(sid).update(status='canceled').status != 'in-progress':
                    continue
            except Exception as error:
                _logger.info(
                    '[reservation] event=cancel_leg_refused reservation_id=%s '
                    'sid=%s error=%s', reservation_id, sid, type(error).__name__)
            try:
                if room_in_use and task.conference_sid:
                    self._twilio_keep_room_open(client, task.conference_sid, sid)
                client.calls(sid).update(status='completed')
            except Exception as error:
                _logger.warning(
                    '[reservation] event=cancel_leg_failed reservation_id=%s '
                    'sid=%s error=%s', reservation_id, sid, type(error).__name__)

    @api.model
    def _twilio_keep_room_open(self, client, room_ref, sid):
        """Let leg `sid` leave the room without ending it. A leg that is not
        in the room ends nothing."""
        try:
            client.conferences(room_ref).participants(sid).update(
                end_conference_on_exit=False)
        except TwilioRestException as error:
            if error.status != 404:
                raise

    @api.model
    def _carrier_bridge_winner_twilio(self, task, leg_ref, room_ref):
        """Make the winning agent's leg audible in the conference."""
        client = self.env['connect.settings'].get_client()
        client.conferences(room_ref or task.conference_sid).participants(
            leg_ref).update(muted=False)

    @api.model
    def _carrier_drop_loser_twilio(self, task, leg_ref, room_ref):
        """Remove a losing agent's leg from the conference.

        endConferenceOnExit is cleared first: a ring-all loser that joined
        before its ringing leg was canceled carries it, and removing it
        would end the room the caller and the winner are bridged in.
        """
        client = self.env['connect.settings'].get_client()
        participant = client.conferences(
            room_ref or task.conference_sid).participants(leg_ref)
        try:
            participant.update(end_conference_on_exit=False)
        except Exception:
            _logger.info(
                'Could not clear endConferenceOnExit for non-winner %s '
                '(likely already gone)', leg_ref)
        participant.delete()

    @api.model
    def _carrier_leg_state_twilio(self, leg_ref):
        """The neutral outcome of leg `leg_ref`, or None while it is live."""
        client = self.env['connect.settings'].get_client()
        return TWILIO_OUTCOMES.get(client.calls(leg_ref).fetch().status)

    @api.model
    def _carrier_redirect_leg_twilio(self, task, purpose, program):
        """Move the caller's leg out of the room onto `program`."""
        body, _mimetype = self.carrier_render('twilio', program)
        return task.queue_id.sudo()._push_twiml_to_call(task.caller_sid, body, task)

    @api.model
    def _carrier_supervise_listen_twilio(self, task, supervisor):
        return self.env['connect.channel.handler.voice']._twilio_add_participant(
            task, supervisor, 'monitor')

    @api.model
    def _carrier_supervise_whisper_twilio(self, task, supervisor):
        return self.env['connect.channel.handler.voice']._twilio_add_participant(
            task, supervisor, 'coach')

    @api.model
    def _carrier_supervise_barge_twilio(self, task, supervisor):
        return self.env['connect.channel.handler.voice']._twilio_add_participant(
            task, supervisor, 'barge')

    @api.model
    def _carrier_unsupervise_twilio(self, task, leg_ref):
        """Drop a supervisor's leg from the task's conference."""
        client = self.env['connect.settings'].sudo().get_client()
        client.conferences(task.conference_sid).participants(leg_ref).delete()

    @api.model
    def _carrier_originate_callback_twilio(self, task):
        return task._twilio_deliver_callback_pin()

    @api.model
    def _carrier_campaign_originate_twilio(self, callout, contact):
        return callout._twilio_originate_call(contact)
