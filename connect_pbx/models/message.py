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
        messages = self.sudo()
        messages -= messages.filtered_domain(self._held_domain())
        if not messages:
            return
        if lines is None:
            lines = messages._own_lines()
        Conversation = self.env['connect.conversation'].sudo()
        for message in messages:
            if message.conversation_id or not message.from_number or not message.to_number:
                continue
            try:
                with self.env.cr.savepoint():
                    channel = 'whatsapp' if (message.message_type or '').lower() == 'whatsapp' else 'sms'
                    line, other = message._conversation_roles(lines)
                    conversation = message._answered_conversation(channel, line, other)
                    if conversation:
                        conversation._complete(message.partner, lines.get(line))
                    else:
                        conversation = Conversation.get_or_create(
                            channel, line, other,
                            partner=message.partner or None,
                            provider=lines.get(line))
                    message.conversation_id = conversation
                    contact, owner = conversation.partner_id, message._owner_company()
                    if not message.partner and contact and (
                            not contact.company_id or not owner or contact.company_id == owner):
                        message.partner = contact
            except Exception:
                # Threading must never lose the message it threads.
                logger.exception('Message %s could not be put in a conversation', message.id)

    def _answered_conversation(self, channel, line, other):
        """The conversation of the last text we sent this person, which a reply continues.

        It can hold their number as someone typed it, so its key is not the reply's.
        """
        if self.direction != 'incoming':
            return self.env['connect.conversation']
        return self.sudo().search([
            ('from_number', '=', line), ('to_number', '=', other), ('direction', '=', 'outgoing'),
            ('conversation_id.channel_type', '=', channel), ('conversation_id.phone_a', '=', line),
        ], order='id desc', limit=1).conversation_id

    def _access_changed(self):
        super()._access_changed()
        messages = self.sudo()
        held = messages.filtered_domain(self._held_domain())
        held._leave_conversation()
        shown = messages - held
        shown._link_conversation()
        shown.conversation_id._compute_last_message()

    def _leave_conversation(self):
        """Take held messages out of their conversations, with the contact only they gave them."""
        for message in self.sudo().filtered('conversation_id'):
            conversation, guess = message.conversation_id, message.partner
            message.write({'conversation_id': False, 'partner': False})
            rest = conversation.message_ids
            if not rest:
                # One a person opened is older than its first message, and stays.
                if conversation.create_date >= message.create_date:
                    conversation.unlink()
            elif guess and conversation.partner_id == guess and guess not in rest.partner:
                conversation.partner_id = False
