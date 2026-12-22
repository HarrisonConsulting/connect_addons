# -*- coding: utf-8 -*-

import logging

from odoo import fields, models, api

logger = logging.getLogger(__name__)


class Number(models.Model):
    _name = 'connect.twilio.number'
    _inherit = ['connect.twilio.number', 'connect.queue.routable']

    # Odoo 19 Pitfall #9 — selection_add must declare
    # ondelete semantics. 'set null' is used because the base
    # connect.twilio.number.destination Selection has no default= (parent uses
    # ondelete='set null' on the field itself). 'set default' would
    # raise AssertionError at registry init.
    destination = fields.Selection(
        selection_add=[('queue', 'Queue')],
        ondelete={'queue': 'set null'},
    )
    sms_enabled = fields.Boolean('SMS Enabled', default=False,
                                  help='Whether this number can send SMS messages')

    @api.model
    def route_call(self, request):
        res = super().route_call(request)
        number = self.search([('phone_number', '=', request['Called'])])
        if number.destination == 'queue' and number.queue:
            event = self.env['connect.carrier'].carrier_event(
                'twilio', request, kind='inbound')
            return number.queue._twilio_markup(
                number._route_to_queue('twilio', event))
        return res
