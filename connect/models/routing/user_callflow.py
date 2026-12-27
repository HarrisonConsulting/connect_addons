# -*- coding: utf-8 -*-
from odoo import fields, models


class ConnectUserCallflowMixin(models.AbstractModel):
    _name = 'connect.user.callflow.mixin'
    _description = 'Connect User Call Flow Step'

    user = fields.Many2one('connect.user', required=True, ondelete='cascade',
        help='User whose incoming calls follow this step.')
    prio = fields.Integer(required=True, default=1, help='Order of the step; lower is tried first.')
    callflow_type = fields.Char(string='Type', required=True,
        help='Where the step rings, such as a SIP phone or the browser.')
