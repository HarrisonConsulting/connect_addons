# -*- coding: utf-8 -*-
"""Call park over Twilio conferences.

A parked caller waits in a conference named after the slot, with the slot's
hold music as its waitUrl. Retrieving a slot rings the agent's browser phone
into that conference.
"""

from odoo import api, models
from odoo.exceptions import UserError
from twilio.twiml.voice_response import Dial, VoiceResponse

ANNOUNCE_VOICE = 'Polly.Ruth-Generative'


class ConnectCarrier(models.AbstractModel):
    _inherit = 'connect.carrier'

    @api.model
    def _twilio_park_status_url(self):
        settings = self.env['connect.settings'].sudo()
        api_url = (settings.get_param('api_url') or '').rstrip('/')
        return '{}/twilio/webhook/callstatus#e={}'.format(
            api_url, settings.get_param('twilio_edge'))

    @api.model
    def _twilio_park_caller_id(self, connect_user):
        caller_id = connect_user.twilio_outgoing_callerid.number
        if not caller_id:
            default = self.env['connect.twilio.outgoing_callerid'].search(
                [('is_default', '=', True)], limit=1)
            caller_id = default.number
        if not caller_id:
            raise UserError('No caller ID available')
        return caller_id

    @api.model
    def _carrier_park_call_twilio(self, slot, leg_ref):
        channel = self.env['connect.channel'].sudo().search([('sid', '=', leg_ref)], limit=1)
        if channel.twilio_room_id:
            raise UserError('Use the conference controls on the call card.')
        response = VoiceResponse()
        announcement = slot._park_announcement()
        if announcement:
            response.say(announcement, voice=ANNOUNCE_VOICE)
        dial = Dial()
        # Without a waitUrl Twilio plays its own hold music. Twilio POSTs to a
        # waitUrl unless told otherwise, and a media URL answers GET.
        hold_music = slot._hold_music_url()
        dial.conference(
            slot.conference_name,
            startConferenceOnEnter=True,
            endConferenceOnExit=False,
            beep=False,
            waitUrl=hold_music,
            waitMethod='GET' if hold_music else None,
        )
        response.append(dial)
        client = self.env['connect.settings'].get_client()
        # Only the other party moves; the softphone ends the parking user's leg.
        client.calls(leg_ref).update(twiml=str(response))

    @api.model
    def _carrier_retrieve_call_twilio(self, slot, connect_user, caller_id, announce=None):
        caller_id = caller_id or self._twilio_park_caller_id(connect_user)
        response = VoiceResponse()
        if announce:
            response.say(announce, voice=ANNOUNCE_VOICE)
        dial = Dial()
        # The room ends when the retrieving agent hangs up.
        dial.conference(
            slot.conference_name,
            startConferenceOnEnter=True,
            endConferenceOnExit=True,
            beep=False,
        )
        response.append(dial)
        client = self.env['connect.settings'].get_client()
        return client.calls.create(
            to='client:{}'.format(connect_user.get_client_identity()),
            from_=caller_id,
            twiml=str(response),
            status_callback=self._twilio_park_status_url(),
            status_callback_event=['initiated', 'answered', 'completed'],
        ).sid
