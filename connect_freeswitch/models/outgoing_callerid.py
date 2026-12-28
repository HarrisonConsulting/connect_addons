import re
from odoo import _, fields, models, api
from odoo.models import Constraint
from odoo.exceptions import ValidationError


class OutgoingCallerID(models.Model):
    _name = 'connect.freeswitch.outgoing_callerid'
    _description = 'FreeSWITCH Outgoing CallerId'
    _order = 'number'
    _rec_names_search = ['number', 'friendly_name']

    name = fields.Char(compute='_get_name', help='Caller ID label built from its name and number.')
    friendly_name = fields.Char(required=True, help='Name shown for this caller ID.')
    number = fields.Char(required=True, help='Number presented to the people called.')
    callerid_type = fields.Selection(
        [('outgoing_callerid', 'Verified number'), ('number', 'Own number')],
        required=True, default='outgoing_callerid',
        help='Whether this is a verified caller ID or one of our own numbers.')
    is_default = fields.Boolean(string='Default',
        help='Use this caller ID when a user has none of their own.')
    callerid_users = fields.One2many(
        comodel_name='connect.user',
        inverse_name='freeswitch_outgoing_callerid', string='callerId Users',
        help='Users who call out with this caller ID.')

    _number_uniq = Constraint('UNIQUE(number)', 'This number is already used!')

    def _get_name(self):
        for rec in self:
            rec.name = '{} "{}"'.format(rec.number, rec.friendly_name)

    @api.constrains('number')
    def _check_number(self):
        # Iterate: a constraint receives a (possibly multi-record)
        # recordset, so self.number would raise "Expected singleton" on a
        # batch create. The single regex also covers the +-prefix check.
        for rec in self:
            if rec.number and not re.match(r'^\+[0-9]+$', rec.number):
                raise ValidationError(
                    _('Number must be in E.164 form: a + followed by digits only.'))

    @api.constrains('is_default')
    def _reset_default(self):
        if self.env.context.get('skip_reset_default'):
            return
        # Only clear the other records when this one is BECOMING the
        # default.
        for rec in self:
            if rec.is_default:
                self.with_context(skip_reset_default=True).search(
                    [('id', '!=', rec.id)]).write({'is_default': False})
