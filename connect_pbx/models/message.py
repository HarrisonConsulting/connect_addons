# -*- coding: utf-8 -*-
"""Thread membership for messages.

connect.conversation groups inbound and outbound messages into a thread; the
back-pointer that makes a message a member of one lives with the thread.
Every message is threaded when it is recorded, whichever provider recorded
it: the line is the number one of the providers owns (connect.message
._own_lines), and the conversation is that line and the other party.
"""

import logging

from odoo import api, fields, models

logger = logging.getLogger(__name__)


class Message(models.Model):
    _name = 'connect.message'
    _inherit = ['connect.message']

    conversation_id = fields.Many2one(
        'connect.conversation', string='Conversation', index=True,
        ondelete='set null',
        help='Thread this message belongs to.')

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records.filtered(lambda m: not m.conversation_id)._link_conversation()
        return records

    def _conversation_roles(self, lines):
        """(line, other party) for this message: the number one of our
        providers owns is the line; without one, the direction decides."""
        self.ensure_one()
        sender, recipient = self.from_number, self.to_number
        if sender in lines and recipient not in lines:
            return sender, recipient
        if recipient in lines and sender not in lines:
            return recipient, sender
        if self.direction == 'outgoing':
            return sender, recipient
        return recipient, sender

    def _link_conversation(self, lines=None):
        """Put each message in the conversation of its line and other party,
        creating the conversation the first time that pair talks."""
        if not self:
            return
        if lines is None:
            lines = self.sudo()._own_lines()
        Conversation = self.env['connect.conversation'].sudo()
        for message in self.sudo():
            if message.conversation_id or not message.from_number or not message.to_number:
                continue
            try:
                with self.env.cr.savepoint():
                    channel = 'whatsapp' if (message.message_type or '').lower() == 'whatsapp' else 'sms'
                    line, other = message._conversation_roles(lines)
                    conversation = Conversation.get_or_create(
                        channel, line, other,
                        partner=message.partner or None,
                        provider=lines.get(line))
                    message.conversation_id = conversation
                    if not message.partner and conversation.partner_id:
                        message.partner = conversation.partner_id
            except Exception:
                # Threading must never lose the message it threads.
                logger.exception('Message %s could not be put in a conversation', message.id)
