# -*- coding: utf-8 -*-
"""A contact's Texts button opens that contact's conversations."""

from odoo import models


class Partner(models.Model):
    _inherit = 'res.partner'

    def _connect_conversation_domain(self):
        """The conversations with this contact, and with its people when it
        is a company, on every line: the ones the contact is set on and the
        ones holding a message the contact sent or received."""
        self.ensure_one()
        partners = self | self.child_ids if self.is_company else self
        return ['|', ('partner_id', 'in', partners.ids),
                ('message_ids.partner', 'in', partners.ids)]

    def _get_connect_messages_count(self):
        """The count on the Texts button is the number of conversations it opens."""
        Conversation = self.env['connect.conversation'].sudo()
        for rec in self:
            rec.connect_messages_count = Conversation.search_count(
                rec._connect_conversation_domain())

    def action_connect_conversations(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id(
            'connect_pbx.action_connect_conversation')
        action.update({
            'name': self.env._('Texts'),
            'domain': self._connect_conversation_domain(),
            'context': {'default_partner_id': self.id},
        })
        return action
