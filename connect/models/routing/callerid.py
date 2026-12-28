# -*- coding: utf-8 -*-
import re

from odoo import api, fields, models
from odoo.exceptions import ValidationError


class ConnectCallerIdMixin(models.AbstractModel):
    _name = 'connect.callerid.mixin'
    _description = 'Connect Outgoing Caller ID'

    name = fields.Char(compute='_get_name', help='Caller ID label built from its name and number.')
    friendly_name = fields.Char(required=True, help='Name shown for this caller ID.')
    number = fields.Char(required=True, help='Number presented to the people called.')
    callerid_type = fields.Selection(
        [('outgoing_callerid', 'Verified number'), ('number', 'Own number')],
        required=True, default='outgoing_callerid',
        help='Whether this is a verified caller ID or one of the numbers the account owns.')
    is_default = fields.Boolean(string='Default',
        help='Use this caller ID when a user has none of their own.')
    sid = fields.Char(readonly=True, help='Identifier the carrier gave the caller ID.')
    status = fields.Char(readonly=True, help='Verification status the carrier reported.')
    validation_code = fields.Char(readonly=True,
        help='Code to enter on the verification call the carrier places.')

    def _get_name(self):
        for rec in self:
            rec.name = '{} "{}"'.format(rec.number, rec.friendly_name)

    @api.constrains('number')
    def _check_number(self):
        for rec in self:
            if rec.number and not re.match(r'^\+[0-9]+$', rec.number):
                raise ValidationError(
                    self.env._('Number must be in E.164 form: a + followed by digits only.'))

    @api.constrains('is_default')
    def _reset_default(self):
        if self.env.context.get('skip_reset_default'):
            return
        # Only clear the other records when this one is becoming the default.
        for rec in self:
            if rec.is_default:
                self.with_context(skip_reset_default=True).search(
                    [('id', '!=', rec.id)]).write({'is_default': False})

    @api.constrains('is_default')
    def _check_default(self):
        for rec in self:
            if rec.is_default:
                if rec.callerid_type == 'outgoing_callerid' and rec.status != 'validated':
                    raise ValidationError(self.env._('Validate the number first!'))

    @api.model_create_multi
    def create(self, vals_list):
        if self.env.context.get('skip_validation'):
            return super().create(vals_list)
        default_type = self.default_get(['callerid_type']).get('callerid_type')
        for vals in vals_list:
            if vals.get('callerid_type', default_type) == 'outgoing_callerid':
                vals['status'] = 'not validated'
        return super().create(vals_list)
