# -*- coding: utf-8 -*-
import logging
from odoo import fields, models, api
from .voiceml_response import Gather, VoiceResponse, Dial
from odoo.addons.connect.models.settings import debug
from .voiceml import pretty_xml

logger = logging.getLogger(__name__)


class CallFlow(models.Model):
    _name = 'connect.voicetel.callflow'
    _inherit = ['connect.callflow.mixin']
    _description = 'VoiceTel Call Flow'
    _order = 'name asc'

    exten = fields.Many2one('connect.voicetel.exten', ondelete='set null', readonly=True,
        help='Extension that reaches this call flow.')
    exten_number = fields.Char(related='exten.number', store=True,
        help='Number of the extension that reaches this call flow.')
    choices = fields.One2many('connect.voicetel.callflow_choice', 'callflow',
        help='Keys or words the caller can use, and where each one goes.')
    gather_action_url = fields.Char(compute='_get_gather_action_url',
        help="Address VoiceTel sends the caller's choice to.")

    def _get_gather_action_url(self):
        settings = self.env['connect.settings'].sudo()
        for rec in self:
            rec.gather_action_url = settings.voicetel_webhook_url(
                'voicetel/webhook/callflow/{}/gather'.format(rec.id))

    @api.private
    def render(self, request=None, params=None):
        self.ensure_one()
        request = dict(request or {})
        params = dict(params or {})
        settings = self.env['connect.settings'].sudo()
        voicemail_record_status_url = settings.voicetel_webhook_url(
            'voicetel/webhook/vm_recordingstatus')
        status_url = settings.voicetel_webhook_url('voicetel/webhook/callstatus')
        action_url = settings.voicetel_webhook_url(
            'voicetel/webhook/{}/call_action/{}'.format(self._name, self.id))
        record_status_url = settings.voicetel_webhook_url('voicetel/webhook/recordingstatus')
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
            callerId = request.get('Caller') or ''
            if callerId.startswith('sip:') or callerId.startswith('client:'):
                callerId = self.env['connect.voicetel.outgoing_callerid'].sudo().search(
                    [('is_default', '=', True)], limit=1).number
                if not callerId:
                    response = VoiceResponse()
                    response.say('Your must configure a default number for caller ID!')
                    return response
            else:
                # VoiceTel drops a <Dial> whose callerId it does not own.
                callerId = self.env['connect.user']._voicetel_owned_caller_id(
                    callerId)
            if settings.calls_are_recorded(callflow=self):
                dial = Dial(callerId=callerId, action=action_url, answerOnBridge=True,
                    record='record-from-answer-dual', recordingStatusCallback=record_status_url,
                    recordingStatusCallbackMethod='POST')
            else:
                dial = Dial(callerId=callerId, action=action_url, answerOnBridge=True)
            for user in self.ring_users:
                # One <Sip> per user: the registrar rings every device
                # registered with that credential, browser phone included.
                if user.voicetel_sip_enabled and user.voicetel_uri:
                    dial.sip('sip:{}'.format(user.voicetel_uri),
                        statusCallbackEvent='answered completed',
                        statusCallback=status_url)
            response.append(dial)
        else:
            if self.voicemail_enabled and self.voicemail_prompt:
                response.pause(length=1)
                self.get_voicemail_prompt_message(response)
                response.record(
                    maxLength=120,
                    finishOnKey='#',
                    playBeep=True,
                    action=self.env['connect.settings'].sudo().voicetel_webhook_url(
                        'voicetel/webhook/callaction'),
                    method='POST',
                    recordingStatusCallbackMethod='POST',
                    recordingStatusCallback=voicemail_record_status_url)
            else:
                response.say('This callflow has no actions! Goodbye!')
                response.pause(length=1)
                response.hangup()
        debug(self, pretty_xml(str(response)))
        return response

    @api.model
    @api.private
    def voicetel_on_call_action(self, flow_id, request):
        response = VoiceResponse()
        if request.get('DialCallStatus') != 'completed':
            callflow = self.browse(flow_id)
            if callflow.voicemail_enabled and callflow.voicemail_prompt:
                record_status_url = self.env['connect.settings'].sudo().voicetel_webhook_url(
                    'voicetel/webhook/vm_recordingstatus')
                response.pause(length=1)
                callflow.get_voicemail_prompt_message(response)
                response.record(
                    maxLength=120,
                    finishOnKey='#',
                    playBeep=True,
                    action=self.env['connect.settings'].sudo().voicetel_webhook_url(
                        'voicetel/webhook/callaction'),
                    method='POST',
                    recordingStatusCallbackMethod='POST',
                    recordingStatusCallback=record_status_url)
            else:
                response.say('Sorry, I could not connect your call. Goodbye!')
                response.pause(length=1)
                response.hangup()
        else:
            response.hangup()
        debug(self, pretty_xml(str(response)))
        return response


class CallflowChoice(models.Model):
    _name = 'connect.voicetel.callflow_choice'
    _description = 'VoiceTel Callflow Choice'

    callflow = fields.Many2one('connect.voicetel.callflow', required=True, ondelete='cascade')
    choice_digits = fields.Char(required=True)
    exten = fields.Many2one('connect.voicetel.exten', ondelete='restrict', required=True)
    speech = fields.Char()
