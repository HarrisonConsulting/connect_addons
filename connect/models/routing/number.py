# -*- coding: utf-8 -*-
from odoo import fields, models


class ConnectNumberMixin(models.AbstractModel):
    _name = 'connect.number.mixin'
    _description = 'Connect Phone Number'

    phone_number = fields.Char(required=True, help='Phone number in E.164 form.')
    friendly_name = fields.Char(help='Name the carrier lists the number under.')
    user = fields.Many2one('connect.user', ondelete='set null',
        help='User the number rings when its destination is a user.')
    is_ignored = fields.Boolean('Ignored',
        help='Skip this number when Odoo updates numbers on the carrier.')
    sid = fields.Char(help='Identifier the carrier gave the number.')
