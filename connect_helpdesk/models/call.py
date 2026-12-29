# -*- coding: utf-8 -*

import logging
from odoo import models, fields, api
from odoo.exceptions import ValidationError
from odoo.addons.connect.models.settings import debug
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

logger = logging.getLogger(__name__)


class HelpdeskCall(models.Model):
    _inherit = 'connect.call'

    ticket = fields.Many2one('helpdesk.ticket', ondelete='set null', tracking=True,
        help='Helpdesk ticket the call is linked to.')

    @api.model
    def on_call_status(self, params):
        call_id = super().on_call_status(params)
        if not call_id:
            debug(self, 'CRM on_call_status error, no call.')
            return call_id
        call = self.browse(call_id)
        if call.ticket:
            return call_id
        try:
            ticket = None
            # No reference was set, so we have a change to set it to a ticket
            if call.direction == 'incoming':
                ticket = self.env['helpdesk.ticket'].get_ticket_by_number(call.caller)
            else:
                ticket = self.env['helpdesk.ticket'].get_ticket_by_number(call.called)
            if ticket:
                debug(self, 'Call {} assign <{}> "{}"'.format(call.id, ticket.id, ticket.name))
                call.ticket = ticket
            else:
                pass
        except Exception as error:
            reraise_if_concurrency_retry(error)
            logger.exception('Update call ticket error:')
        return call_id

    def create_ticket_button(self):
        self.ensure_one()
        name_number = self.caller if self.direction == 'incoming' else self.called
        context = {
            'connect_call_id': self.id,
            'default_partner_phone': name_number,
            'default_partner_id': self.partner.id,
        }
        # Check if it's a click on a call with existing partner (linking)
        if not self.ticket:
            ticket = self.env['helpdesk.ticket'].get_ticket_by_number(name_number)
            if ticket:
                self.sudo().ticket = ticket
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'helpdesk.ticket',
            'res_id': self.ticket.id,
            'name': self.ticket.name if self.ticket else 'New ticket',
            'view_mode': 'form',
            'view_type': 'form',
            'target': 'current',
            'context': context,
        }

    can_open_ticket = fields.Boolean(compute='_compute_can_open_ticket',
        help='Whether the current user can review the linked ticket record.')

    @api.depends('ticket')
    @api.depends_context('uid')
    def _compute_can_open_ticket(self):
        for call in self:
            call.can_open_ticket = bool(call.ticket and call.ticket.has_access('read'))

    def action_open_ticket(self):
        self.ensure_one()
        return self._action_open_review_record(self.ticket)

    def unlink_ticket(self):
        self.ensure_one()
        self.ticket = False

    def get_widget_fields(self):
        fields = super().get_widget_fields()
        fields.append('ticket')
        return fields
