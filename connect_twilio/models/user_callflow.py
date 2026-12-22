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
    _description = 'Twilio User Callflow'

    user = fields.Many2one('connect.user', required=True, ondelete='cascade',
        help='User whose incoming calls follow this step.')
    prio = fields.Integer(required=True, default=1, help='Order of the step; lower is tried first.')
    callflow_type = fields.Char(string='Type', required=True,
        help='Where the step rings, such as a SIP phone or the browser.')
    method = fields.Char(required=True, help='Method that renders the step.')
