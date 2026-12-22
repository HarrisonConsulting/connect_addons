"""What a person reads of a phone number: its last four digits and nothing else. A SIP address is shown whole,
except that a user part which is a phone number shows as its last four digits.

A phone number is personal data. The numbers stay whole on the rows, because calls need them, and
these computed fields are the only form customer screens and lists show. The company's own listed
numbers and caller IDs are business numbers and are shown whole, where they are not on this list.
"""
from odoo import api, fields, models

from ..tools.privacy import last4, sip_shown

IN_THE_BROWSER = 'In the browser'


def shown(value, number=True):
    """The last four digits of a phone number, or a SIP address shown as `sip_shown` does."""
    return (last4(value) if number else sip_shown(value)) or False


def _seat_shown(seat):
    """What a person reads of a seat: In the browser, or its address as `shown` gives it."""
    if seat.endpoint_type == 'browser':
        return IN_THE_BROWSER
    return shown(seat.identity, False)


class EndpointDisplay(models.Model):
    _inherit = 'connect.apidaze.endpoint'

    identity_display = fields.Char(
        compute='_compute_numbers_shown', string='Rings first',
        help='The SIP address that rings first, shown whole unless its user part is a phone number, which shows '
             'as its last four digits. A browser seat shows as In the browser.')

    @api.depends('identity', 'endpoint_type')
    def _compute_numbers_shown(self):
        for rec in self:
            rec.identity_display = _seat_shown(rec)

    @api.depends('identity', 'endpoint_type')
    def _compute_display_name(self):
        # A many2one to a phone shows the same last four digits, so no list or form can spell it out.
        for rec in self:
            rec.display_name = _seat_shown(rec) or ''


class IntentDisplay(models.Model):
    _inherit = 'connect.apidaze.intent'

    endpoint_display = fields.Char(
        compute='_compute_numbers_shown', string='Rang first',
        help='The phone that rang first, as its last four digits.')
    destination_display = fields.Char(
        compute='_compute_numbers_shown', string='Number called',
        help='The number that was called, as its last four digits.')

    @api.depends('endpoint', 'destination')
    def _compute_numbers_shown(self):
        for rec in self:
            rec.endpoint_display = shown(rec.endpoint, False)
            rec.destination_display = shown(rec.destination)


class InboundDisplay(models.Model):
    _inherit = 'connect.apidaze.inbound'

    caller_display = fields.Char(
        compute='_compute_numbers_shown', string='Caller ends in',
        help='Who called, as the last four digits of their number.')
    forwarded_display = fields.Char(
        compute='_compute_numbers_shown', string='Forwarded to ends in',
        help='The number the call was last forwarded to, as its last four digits.')

    @api.depends('caller', 'forwarded_to')
    def _compute_numbers_shown(self):
        for rec in self:
            rec.caller_display = shown(rec.caller)
            rec.forwarded_display = shown(rec.forwarded_to)
