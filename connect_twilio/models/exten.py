# -*- coding: utf-8 -*-
from odoo import fields, models, api
from odoo.models import Constraint
from twilio.twiml.voice_response import VoiceResponse


class Exten(models.Model):
    _name = 'connect.twilio.exten'
    _inherit = ['connect.exten.mixin']
    _description = 'Twilio Extension'
    _order = 'number'

    dst = fields.Reference(
        string='Destination',
        ondelete='cascade',
        required=False,
        selection=[
            ('connect.user', 'User'),
            ('connect.twilio.callflow', 'Call Flow'),
            ('connect.twilio.twiml', 'TwiML'),
        ],
        compute='_get_dst', inverse='_set_dst',
        help='User, call flow or other destination the extension reaches.')
    is_published = fields.Boolean('Published',
        help='List this extension among those an AI agent may offer to transfer to.')

    _number_uniq = Constraint('UNIQUE(number)', 'This extension number is already defined!')

    @api.model
    def _user_exten_field(self):
        return 'twilio_exten'

    def _render_unconfigured(self):
        response = VoiceResponse()
        response.say('Extension not configured!')
        return response.to_xml()
