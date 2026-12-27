# -*- coding: utf-8 -*-
"""The Twilio number a user presents as caller ID."""

from odoo import fields, models


class ConnectUser(models.Model):
    _inherit = 'connect.user'

    callerid_number = fields.Many2one(
        'connect.twilio.number', ondelete='restrict',
        help='DID used as this user\'s caller ID when no outgoing caller ID is set.')
