# -*- coding: utf-8 -*-
"""connect.channel.handler.sms — Twilio Conversations SMS channel.

SMS uses the same Twilio Conversations primitive as chat (each phone
number's messages thread together as a Conversation). Most of the
runtime is identical to `channel_chat`; we inherit and override only
where SMS semantics diverge (no `typing` indicator; supervisor coach
falls back to Conversations side-channel because SMS-out-of-band is
ambiguous).
"""

import logging

from odoo import _, models

_logger = logging.getLogger(__name__)


class ConnectChannelHandlerSms(models.AbstractModel):
    _name = 'connect.channel.handler.sms'
    _inherit = 'connect.channel.handler.chat'
    _description = 'SMS Channel Handler (Twilio Conversations)'

    # SMS surface is delegated to the chat handler — Twilio Conversations
    # treats SMS and Web Chat as participant-bearing Conversations; the
    # only operator-facing difference is the customer's identity prefix
    # ('whatsapp:', '+1...', vs chat user). Override hooks if required.

    def offer(self, reservation):
        # Mirror chat's offer; structured log uses `channel=sms` so the
        # observability surface distinguishes channels.
        result = super().offer(reservation)
        if result:
            _logger.info(
                '[channel:sms] event=channel_offer channel=sms '
                'task_id=%s agent_id=%s handler_class=%s',
                reservation.task_id.id, reservation.agent_id.id,
                self._name)
        return result

    def get_console_subtitle(self, task, reservation=None):
        if task.caller_number:
            return _('SMS conversation with %s') % task.caller_number
        return super().get_console_subtitle(task, reservation)
