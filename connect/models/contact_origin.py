# -*- coding: utf-8 -*-
from odoo import fields, models

from .contact_egress import KINDS_COVERED


class ContactOrigin(models.Model):
    """A provider or caller whose contacts reach the gate."""
    _name = 'connect.contact.origin'
    _description = 'Contact origin'
    _order = 'key'

    key = fields.Char(required=True, help='Key the gate records, such as twilio, iap or sms_twilio.')
    name = fields.Char(required=True, translate=True, help='Name an admin reads.')
    module = fields.Char(help='Module that sends for this origin.')
    channels = fields.Char(help='Channels this origin sends on, comma separated.')
    inbound_intake = fields.Boolean(
        help='The origin\'s inbound handler writes revocation intake.')
    gated_end_to_end = fields.Boolean(
        compute='_compute_gated_end_to_end',
        help='Every installed egress register row for this origin is gated or '
             'needs no gate, and at least one is gated.')

    _key_uniq = models.UniqueIndex('(key)', 'An origin key is recorded once.')

    def _compute_gated_end_to_end(self):
        installed = self.env['connect.contact.egress']._installed_modules()
        rows = self.env['connect.contact.egress'].sudo().search(
            [('origin_key', 'in', self.mapped('key'))])
        for origin in self:
            mine = rows.filtered(lambda r: r.origin_key == origin.key and r.module in installed)
            origin.gated_end_to_end = bool(mine) and any(r.gated for r in mine) and all(
                r.gated or r.kind in KINDS_COVERED for r in mine)
