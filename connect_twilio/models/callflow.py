# -*- coding: utf-8 -*-
import logging
from urllib.parse import urljoin
from odoo import fields, models, api
from odoo.exceptions import ValidationError
from twilio.twiml.voice_response import Gather, VoiceResponse, Client, Dial
from odoo.addons.connect.models.settings import debug

from .twilio_api import RETRY

logger = logging.getLogger(__name__)


class CallFlow(models.Model):
    _name = 'connect.twilio.callflow'
    _inherit = ['connect.callflow.mixin']
    _description = 'Twilio Call Flow'
    _order = 'name asc'

    exten = fields.Many2one('connect.twilio.exten', ondelete='set null', readonly=True,
        help='Extension that reaches this call flow.')
    exten_number = fields.Char(related='exten.number', store=True,
        help='Number of the extension that reaches this call flow.')
    choices = fields.One2many('connect.twilio.callflow_choice', 'callflow',
        help='Keys or words the caller can use, and where each one goes.')
    ring_contact_manager = fields.Boolean('Ring contact manager first',
        help="Ring the caller's account manager before the call flow, when the caller is known.")
    ring_contact_manager_timeout = fields.Integer('Manager ring timeout', default=15,
        help='Seconds to ring the account manager before going on with the call flow.')
    ring_contact_manager_prompt = fields.Text(
        'Manager prompt', default='Please wait while I connect you to your account manager.',
        help='Message played before the account manager is rung.')
    gather_action_url = fields.Char(compute='_get_gather_action_url',
        help="Address Twilio sends the caller's choice to.")

    def _get_gather_action_url(self):
        api_url = self.env['connect.settings'].get_param('api_url')
        edge = self.env['connect.settings'].get_param('twilio_edge')
        for rec in self:
            rec.gather_action_url = urljoin(api_url,
                'twilio/webhook/callflow/{}/gather#e={}'.format(rec.id, edge))

    @api.constrains('ring_contact_manager', 'ring_contact_manager_timeout')
    def _check_manager_timeout(self):
        for flow in self:
            if flow.ring_contact_manager and not 5 <= flow.ring_contact_manager_timeout <= 60:
                raise ValidationError('Manager ring timeout must be between 5 and 60 seconds.')

    def _ring_manager(self, request):
        caller = request.get('Caller') or request.get('From') or ''
        if not self.env['connect.settings'].get_param('twilio_verify_requests'):
            return
        if not caller.startswith('+') or request.get('Direction', 'inbound') != 'inbound':
            return
        # Ambiguous ownership must not direct a customer to a different
        # account's salesperson. Leave those calls on the normal IVR.
        partners = self.env['res.partner'].sudo().search([('phone_mobile_search', '=', caller)], limit=2)
        if len(partners) != 1 or not partners.user_id.active:
            return
        manager = partners.user_id.connect_user[:1]
        if not manager or not manager.active:
            return
        flow = self.env['connect.twilio.user_callflow'].sudo().search([
            ('user', '=', manager.id), ('callflow_type', 'in', ['client', 'sip'])],
            order='prio, id', limit=1)
        if not flow:
            return
        settings = self.env['connect.settings']
        url = urljoin(settings.get_param('api_url'), 'twilio/webhook/callflow/%s/manager#e=%s' % (
            self.id, settings.get_param('twilio_edge')))
        response = VoiceResponse()
        if self.ring_contact_manager_prompt:
            response.say(self.ring_contact_manager_prompt, language=self.language, voice=self.voice)
        options = {'dial_action_url': url, 'ring_timeout': self.ring_contact_manager_timeout,
                   'record_calls': self.record_calls, 'CallerName': partners.name}
        renderer = manager.render_sip if flow.callflow_type == 'sip' else manager.render_client
        renderer(response, dict(request, Caller=caller), options)
        return response

    def _manager_result(self, data):
        if (data.get('DialCallStatus') in ('no-answer', 'busy', 'failed')
                and data.get('CallStatus') not in ('completed', 'canceled', 'failed', 'no-answer', 'busy')):
            return self.render(data, {'skip_manager': True})
        return '<Response><Hangup/></Response>'

    @api.private
    def render(self, request=None, params=None):
        self.ensure_one()
        request, params = request or {}, params or {}
        if self.ring_contact_manager and not (params.get('invalid_input') or params.get('skip_manager')):
            manager_dial = self._ring_manager(request)
            if manager_dial:
                return manager_dial
        api_url = self.env['connect.settings'].sudo().get_param('api_url')
        edge = self.env['connect.settings'].sudo().get_param('twilio_edge')
        voicemail_record_status_url = urljoin(api_url,
            'twilio/webhook/vm_recordingstatus#e={}'.format(edge) + RETRY)
        status_url = urljoin(api_url, 'twilio/webhook/callstatus#e={}'.format(edge))
        action_url = urljoin(api_url, 'twilio/webhook/{}/call_action/{}#e={}'.format(self._name, self.id, edge))
        record_status_url = urljoin(api_url, 'twilio/webhook/recordingstatus#e={}'.format(edge) + RETRY)
        invalid_input = params.get('invalid_input')
        response = VoiceResponse()
        if invalid_input:
            self.get_gather_invalid_input_message(response)
        if self.prompt_message and self.gather_input:
            gather = Gather(
                action=self.gather_action_url,
                method='POST',
                timeout=self.gather_timeout,
                numDigits=str(self.gather_digits),
                input=self.gather_input_type,
                language=self.language,
                hints=self._get_gather_hints(),
            )
            self.get_prompt_message(gather)
            response.append(gather)
        elif self.prompt_message:
            self.get_prompt_message(response)
        if self.ring_users:
            callerId = request.get('Caller') or request.get('From') or ''
            if callerId.startswith('sip:') or callerId.startswith('client:'):
                callerId = self.env['connect.twilio.outgoing_callerid'].sudo().search(
                    [('is_default', '=', True)], limit=1).number
                if not callerId:
                    response = VoiceResponse()
                    response.say('Your must configure a default number for caller ID!')
                    return response
            recorded = self.env['connect.settings'].sudo().calls_are_recorded(callflow=self)
            if recorded:
                dial = Dial(callerId=callerId, action=action_url,
                    record='record-from-answer-dual', recordingStatusCallbackEvent='completed absent', recordingStatusCallback=record_status_url)
            else:
                dial = Dial(callerId=callerId, action=action_url)
            rings_client = False
            rings_sip = False
            for user in self.ring_users:
                callflows = self.env['connect.twilio.user_callflow'].sudo().search(
                    [('callflow_type', 'in', ['sip', 'client']), ('user', '=', user.id)], order='prio')
                for callflow in callflows:
                    if callflow.callflow_type == 'sip':
                        rings_sip = True
                        dial.sip('sip:{}'.format(user.uri),
                            statusCallbackEvent='answered completed',
                            statusCallback=status_url)
                    else:
                        client = Client(
                            statusCallbackEvent='answered completed',
                            statusCallback=status_url)
                        client.identity(user.get_client_identity())
                        client.parameter(name='CallerName', value=callerId)
                        dial.append(client)
                        rings_client = True
            # The winning endpoint is unknown while the group is ringing.
            if recorded and rings_client and not rings_sip and (request.get('Caller') or '').startswith('+'):
                self.env['connect.channel']._twilio_live_media(
                    response, request, 'inbound')
            response.append(dial)
        else:
            if self.voicemail_enabled and self._has_voicemail_prompt():
                self._on_voicemail(request)
                response.pause(length=1)
                self.get_voicemail_prompt_message(response)
                response.record(
                    maxLength=120,
                    finishOnKey='#',
                    playBeep=True,
                    recordingStatusCallbackEvent='completed absent', recordingStatusCallback=voicemail_record_status_url)
            else:
                response.say('This callflow has no actions! Goodbye!')
                response.pause(length=1)
                response.hangup()
        debug(self, 'Rendered Twilio call flow %s' % self.id)
        return response

    @api.private
    @api.model
    def on_call_action(self, flow_id, request):
        rejoin = self.env['connect.call']._conference_rejoin_twiml(request)
        if rejoin:
            return rejoin
        response = VoiceResponse()
        if request.get('DialCallStatus') != 'completed':
            callflow = self.browse(flow_id)
            if callflow.voicemail_enabled and callflow._has_voicemail_prompt():
                callflow._on_voicemail(request)
                api_url = self.env['connect.settings'].sudo().get_param('api_url')
                edge = self.env['connect.settings'].sudo().get_param('twilio_edge')
                record_status_url = urljoin(api_url, 'twilio/webhook/vm_recordingstatus#e={}'.format(edge) + RETRY)
                response.pause(length=1)
                callflow.get_voicemail_prompt_message(response)
                response.record(
                    maxLength=120,
                    finishOnKey='#',
                    playBeep=True,
                    recordingStatusCallbackEvent='completed absent', recordingStatusCallback=record_status_url)
            else:
                response.say('Sorry, I could not connect your call. Goodbye!')
                response.pause(length=1)
                response.hangup()
        else:
            response.hangup()
        debug(self, 'Rendered dial result for call flow %s' % flow_id)
        return response


class CallflowChoice(models.Model):
    _name = 'connect.twilio.callflow_choice'
    _description = 'Twilio Callflow Choice'

    callflow = fields.Many2one('connect.twilio.callflow', required=True, ondelete='cascade',
        help='Call flow this choice belongs to.')
    choice_digits = fields.Char(required=True, help='Keys the caller presses for this choice.')
    exten = fields.Many2one('connect.twilio.exten', ondelete='restrict', required=True,
        help='Extension the call goes to for this choice.')
    speech = fields.Char(help='Words the caller can say for this choice.')
