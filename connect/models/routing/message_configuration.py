# -*- coding: utf-8 -*-
import ast

from odoo import api, fields, models
from odoo.exceptions import ValidationError


class ConnectMessageConfigurationMixin(models.AbstractModel):
    _name = 'connect.message.configuration.mixin'
    _description = 'Connect Message Handling Configuration'

    destination = fields.Selection([
        ('res.partner', 'Partner'),
    ], required=True, default='res.partner', ondelete={'res.partner': 'set default'},
        help='Destination model to create records from messages.')
    default_values = fields.Text(default='{}',
        help='Values, as a Python dictionary, given to records created from incoming messages.')

    @api.constrains('default_values')
    def _check_default_values(self):
        for rec in self:
            try:
                dict(ast.literal_eval(rec.default_values or '{}'))
            except Exception as e:
                raise ValidationError(self.env._(
                    "Invalid expression, it must be a literal python dictionary definition e.g. '{\'field\': \'value\'}'"
                )) from e
