# -*- coding: utf-8 -*-
"""WhatsApp conversations sent through Twilio senders."""

from odoo import api, models


class Conversation(models.Model):
    _inherit = 'connect.conversation'

    @api.model
    def _whatsapp_sender(self, number=None):
        Sender = self.env['connect.whatsapp_sender']
        sender = Sender.search([('number', '=', number)], limit=1) if number else Sender
        return sender or Sender.get_default_sender() or None
