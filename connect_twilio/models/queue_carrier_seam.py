# -*- coding: utf-8 -*-
"""Twilio's implementation of the queue and campaign carrier seam."""

import logging

from odoo import api, models

from odoo.addons.connect.tools import carrier as neutral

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
    def _carrier_event_twilio(self, params):
        params = dict(params or {})
        status = params.get('CallStatus')
        conference_event = params.get('StatusCallbackEvent')
        if conference_event in TWILIO_CONFERENCE_EVENTS:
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
            leg_ref=params.get('CallSid'),
            parent_ref=params.get('ParentCallSid'),
            room_ref=params.get('ConferenceSid'),
            outcome=TWILIO_OUTCOMES.get(status),
            digits=params.get('Digits'),
            params=params,
        )

    @api.model
    def _carrier_render_twilio(self, program):
        from twilio.twiml.voice_response import VoiceResponse
        response = VoiceResponse()
        for verb in program:
            self._twilio_render_verb(response, verb)
        return str(response), 'text/xml'

    @api.model
    def _twilio_render_verb(self, target, verb):
        queue = self.env['connect.queue']
        if isinstance(verb, neutral.Say):
            kwargs = {}
            if verb.voice:
                kwargs['voice'] = verb.voice
            if verb.lang:
                kwargs['language'] = verb.lang
            target.say(verb.text, **kwargs)
        elif isinstance(verb, neutral.Play):
            target.play(verb.url)
        elif isinstance(verb, neutral.Pause):
            target.pause(length=verb.seconds)
        elif isinstance(verb, neutral.Gather):
            gather = target.gather(
                num_digits=verb.digits, timeout=verb.timeout, method='POST',
                action=queue._bridge_url(verb.event))
            for prompt in verb.prompts:
                self._twilio_render_verb(gather, prompt)
        elif isinstance(verb, neutral.Record):
            target.record(
                max_length=verb.max_seconds, finish_on_key='#', play_beep=True,
                recording_status_callback=queue._bridge_url(verb.event),
                recording_status_callback_method='POST')
        elif isinstance(verb, neutral.Park):
            dial = target.dial()
            kwargs = dict(
                start_conference_on_enter=False,
                end_conference_on_exit=verb.end_on_exit,
                beep=False,
                status_callback=queue._bridge_url('task_conference_status'),
                status_callback_event='start end join leave',
                status_callback_method='POST',
            )
            if verb.wait_event:
                kwargs.update(wait_url=queue._bridge_url(verb.wait_event),
                              wait_method='POST')
            if verb.record:
                kwargs['record'] = 'record-from-start'
            dial.conference(verb.room, **kwargs)
        elif isinstance(verb, neutral.Dial):
            kwargs = {'timeout': verb.timeout}
            if verb.caller_id:
                kwargs['caller_id'] = verb.caller_id
            if verb.record:
                kwargs['record'] = 'record-from-answer'
            if verb.on_end:
                kwargs.update(action=queue._bridge_url(verb.on_end), method='POST')
            dial = target.dial(**kwargs)
            for endpoint in verb.targets:
                if endpoint.startswith('client:'):
                    dial.client(endpoint.split(':', 1)[1])
                elif endpoint.startswith('sip:'):
                    dial.sip(endpoint)
                else:
                    dial.number(endpoint)
        elif isinstance(verb, neutral.Redirect):
            if verb.event:
                target.redirect(queue._bridge_url(verb.event), method='POST')
            else:
                target.redirect('')
        elif isinstance(verb, neutral.Leave):
            target.leave()
        elif isinstance(verb, neutral.Hangup):
            target.hangup()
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
    # Capabilities
    # ------------------------------------------------------------------

    @api.model
    def _carrier_park_twilio(self, task):
        return task.queue_id.sudo()._caller_conference_twiml(task)

    @api.model
    def _carrier_hold_loop_twilio(self, task, request=None):
        return task.queue_id.sudo()._render_conference_wait(task, request or {})

    @api.model
    def _carrier_offer_leg_twilio(self, reservation):
        dispatcher = self.env['connect.dispatcher']
        if reservation.task_id.is_bridge:
            return dispatcher._dial_agent_for_bridge(reservation)
        return dispatcher._dial_agent_standard(reservation)

    @api.model
    def _carrier_cancel_leg_twilio(self, reservation, channels):
        """End each live agent leg: `completed` ends an answered leg, and
        Twilio refuses it on a ringing one, which `canceled` ends."""
        try:
            client = self.env['connect.settings'].get_client()
        except Exception:
            _logger.exception(
                '[reservation] event=cancel_legs_no_client reservation_id=%s',
                reservation.id)
            return
        for ch in channels:
            try:
                client.calls(ch.sid).update(status='completed')
            except Exception:
                try:
                    client.calls(ch.sid).update(status='canceled')
                except Exception:
                    _logger.warning(
                        '[reservation] event=cancel_leg_failed '
                        'reservation_id=%s sid=%s', reservation.id, ch.sid)

    @api.model
    def _carrier_redirect_leg_twilio(self, task, purpose):
        """Move the caller's leg out of the room to the `purpose` treatment."""
        queue = task.queue_id
        if purpose == 'overflow':
            twiml = queue._handle_queue_overflow(task)
        elif purpose == 'callback_offer':
            twiml = queue._render_callback_offer_twiml(task)
        else:
            raise ValueError('Unknown redirect purpose: %s' % purpose)
        return queue._push_twiml_to_call(task.caller_sid, twiml, task)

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
