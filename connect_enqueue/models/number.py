# -*- coding: utf-8 -*-

import logging

from odoo import fields, models, api

logger = logging.getLogger(__name__)


class Number(models.Model):
    _inherit = 'connect.twilio.number'

    # Odoo 19 Pitfall #9 — selection_add must declare
    # ondelete semantics. 'set null' is used because the base
    # connect.twilio.number.destination Selection has no default= (parent uses
    # ondelete='set null' on the field itself). 'set default' would
    # raise AssertionError at registry init.
    destination = fields.Selection(
        selection_add=[('queue', 'Queue')],
        ondelete={'queue': 'set null'},
    )
    queue = fields.Many2one('connect.queue', ondelete='set null')
    sms_enabled = fields.Boolean('SMS Enabled', default=False,
                                  help='Whether this number can send SMS messages')

    def write(self, vals):
        if 'destination' in vals:
            if 'queue' != vals['destination']:
                vals.update({'queue': None})
        return super().write(vals)

    @api.model
    def route_call(self, request):
        res = super().route_call(request)
        number = self.search([('phone_number', '=', request['Called'])])
        if number.destination == 'queue' and number.queue:
            return number.queue.render(request)
        return res
