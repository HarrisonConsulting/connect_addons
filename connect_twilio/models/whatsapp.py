"""WhatsApp addressing shared by Messaging and Voice."""

import re

from odoo.exceptions import ValidationError
from twilio.twiml.voice_response import VoiceResponse


def is_phone(address):
    return bool(isinstance(address, str) and re.fullmatch(r'\+[1-9][0-9]{6,14}', address))


def is_bsuid(address):
    return bool(isinstance(address, str) and re.fullmatch(r'[A-Z]{2}\.(?:ENT\.)?[A-Za-z0-9]{1,128}', address))


def address(value):
    return value.removeprefix('whatsapp:') if isinstance(value, str) else ''


def dial_whatsapp(env, sender, recipient, callback, request=None, **options):
    """Use a regular voice endpoint for the employee and WhatsApp for the customer.

    REQUEST is the browser leg's own request. With it, the call is offered to live media.
    """
    if not sender or sender.no_sync or sender.status != 'ONLINE' or not is_phone(sender.number):
        raise ValidationError('Select an online WhatsApp sender with a phone number.')
    if sender.twilio_account_sid and sender.twilio_account_sid != env['connect.settings'].get_param('account_sid'):
        raise ValidationError('Select a WhatsApp sender from the active account.')
    env['connect.twilio.whatsapp.permission']._require_grant(sender.number, recipient)
    response = VoiceResponse()
    if request:
        env['connect.channel']._twilio_live_media(response, request, 'outbound')
    dial = response.dial(caller_id='whatsapp:' + sender.number,
                         time_limit=int(env['connect.settings'].sudo().get_param('call_duration_limit')),
                         **options)
    dial.whats_app(recipient, status_callback=callback,
                   status_callback_event='initiated ringing answered completed')
    return response.to_xml()
