# -*- coding: utf-8 -*-
from odoo import fields, models, api
from odoo.models import Constraint
from .voiceml_response import VoiceResponse

AGENT = 'mnx.agent'


class Exten(models.Model):
    _name = 'connect.voicetel.exten'
    _inherit = ['connect.exten.mixin']
    _description = 'VoiceTel Extension'
    _order = 'number'

    dst = fields.Reference(
        string='Destination',
        ondelete='cascade',
        required=False,
        selection='_dst_models',
        compute='_get_dst', inverse='_set_dst',
        help='User, call flow, voice agent or other destination the extension reaches.')

    _number_uniq = Constraint('UNIQUE(number)', 'This extension number is already defined!')

    @api.model
    def _dst_models(self):
        models_ = [
            ('connect.user', 'User'),
            ('connect.voicetel.callflow', 'Call Flow'),
            ('connect.voicetel.voiceml', 'VoiceML'),
        ]
        # A voice agent can be reached only while its module is installed.
        if self._has_agents():
            models_.append((AGENT, 'Voice agent'))
        return models_

    @api.model
    def _has_agents(self):
        return AGENT in self.env and hasattr(self.env.registry.get('voice.conversation'), '_agent_door')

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
        if self.dst._name == AGENT:
            return self._agent_door(request)
        return super()._render_dst(request, params)

    @api.private
    def _agent_door(self, request, answer=None):
        """The voice agent's check of who is on the call, or the agent once it is passed.

        ``answer`` is None on arrival, the keys the person typed, or '' for none. The
        first menu that offers this extension also supplies the choice that reaches a
        person, for whoever the agent cannot take.
        """
        self.ensure_one()
        request = request or {}
        if not self._has_agents():
            return self._render_unconfigured()
        outbound = (request.get('Direction') or 'inbound').startswith('outbound')
        number = request.get('From') or request.get('Caller') or ''
        called = request.get('To') or request.get('Called') or ''
        if outbound:
            number, called = called, number
        flow = self.env['connect.voicetel.callflow_choice'].sudo().search([('exten', '=', self.id)], limit=1).callflow
        spoken = request.get('SpokenPhrase' if answer is None else 'SpeechResult')
        human = flow.choices.filtered(lambda choice: choice.exten.dst and choice.exten.model != AGENT)[:1]
        step = self.env['voice.conversation'].sudo()._agent_door(
            'voicetel', self.sudo().dst, number, called, request.get('CallSid') or '',
            'agent_door:%d' % self.id, answer=answer, outbound=outbound,
            person=human and {'event': 'flow:%d' % flow.id, 'key': human.choice_digits},
            **({'consent': flow.prompt_message} if flow.asks_ai_consent else {}),
            **({'spoken': spoken} if spoken else {}))
        if step.get('media'):
            if flow.record_calls:
                self.env['connect.channel'].sudo()._voicetel_record_call(request.get('CallSid'))
            response = self.env['connect.voicetel.media']._media_response(step['media'])
            return response.to_xml() if response else self._render_unconfigured()
        return self.env['connect.carrier'].sudo()._carrier_render_voicetel(step['program'])[0]
