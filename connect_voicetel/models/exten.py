# -*- coding: utf-8 -*-
from odoo import fields, models, api
from odoo.models import Constraint
from .voiceml_response import VoiceResponse


class Exten(models.Model):
    _name = 'connect.voicetel.exten'
    _inherit = ['connect.exten.mixin']
    _description = 'VoiceTel Extension'
    _order = 'number'

    dst = fields.Reference(
        string='Destination',
        ondelete='cascade',
        required=False,
        selection=[
            ('connect.user', 'User'),
            ('connect.voicetel.callflow', 'Call Flow'),
            ('connect.voicetel.voiceml', 'VoiceML'),
        ],
        compute='_get_dst', inverse='_set_dst',
        help='User, call flow or other destination the extension reaches.')

    _number_uniq = Constraint('UNIQUE(number)', 'This extension number is already defined!')

    @api.model
    def _user_exten_field(self):
        return 'voicetel_exten'

    def _render_unconfigured(self):
        response = VoiceResponse()
        response.say('Extension not configured!')
        return response.to_xml()

    def _render_dst(self, request, params):
        """A connect.user renders through its VoiceTel entry point, so the
        method name never collides with another provider's user dialplan."""
        self.ensure_one()
        if self.dst._name == 'connect.user':
            return self.dst.voicetel_render(request=request, params=params)
        return super()._render_dst(request, params)
