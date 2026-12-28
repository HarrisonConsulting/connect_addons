# -*- coding: utf-8 -*-
"""The Twilio callflow a call reached voicemail through."""

from odoo import fields, models


class ConnectCall(models.Model):
    _inherit = 'connect.call'

    callflow_id = fields.Many2one(
        'connect.twilio.callflow', ondelete='set null', string='Call Flow',
        index=True, readonly=True,
        help='Provider callflow that routed this call to voicemail.',
    )
