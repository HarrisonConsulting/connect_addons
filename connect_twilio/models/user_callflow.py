# -*- coding: utf-8 -*-
from odoo import fields, models


class UserCallflowCall(models.Model):
    _name = 'connect.twilio.user_callflow_call'
    _log_access = False
    _description = 'Twilio User Callflow Call'

    call = fields.Many2one('connect.call', required=True, ondelete='cascade',
        help='Call the step was tried on.')
    callflow = fields.Many2one('connect.twilio.user_callflow', required=True, ondelete='cascade',
        help="Step of the user's call flow that was tried.")


class UserCallflow(models.Model):
    _name = 'connect.twilio.user_callflow'
    _inherit = ['connect.user.callflow.mixin']
    _description = 'Twilio User Callflow'

    method = fields.Char(required=True, help='Method that renders the step.')
