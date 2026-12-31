# -*- coding: utf-8 -*-
from odoo.http import request, Controller, route
from ..models.carrier import PROVIDER
from ..models.exten import AGENT
from ..tools import canonical_call_params

INVALID = '<Response><Say>Invalid VoiceTel request!</Say></Response>'


def _webhook_env(model):
    return request.env[model].with_user(
        request.env.ref("connect.user_connect_webhook"))


class ConnectVoiceTelController(Controller):
    """VoiceML webhooks.

    VoiceML signs every callback and every VoiceML fetch with
    X-Twilio-Signature keyed with the account api_key, over the URL as
    transmitted plus the POST form (ADR-066 decision 8). These routes are
    auth='public', so the signature is the only gate: every missing
    precondition rejects the request.
    """

    @staticmethod
    def check_signature():
        return request.env['connect.carrier'].sudo().carrier_verify(
            PROVIDER, request.httprequest)

    @route('/voicetel/webhook/domain', methods=['POST'], type='http', auth='public', csrf=False)
    def domain_webhook(self, **kw):
        if not self.check_signature():
            return INVALID
        res = _webhook_env('connect.voicetel.domain').route_call(canonical_call_params(kw))
        return f'{res}'

    @route('/voicetel/webhook/callstatus', methods=['POST'], type='http', auth='public', csrf=False)
    def callstatus_webhook(self, **kw):
        if not self.check_signature():
            return ''
        res = _webhook_env('connect.call').on_voicetel_call_status(canonical_call_params(kw))
        return f'{res}'

    @route('/voicetel/webhook/number', methods=['POST'], type='http', auth='public', csrf=False)
    def number_webhook(self, **kw):
        if not self.check_signature():
            return INVALID
        res = _webhook_env('connect.voicetel.number').route_call(canonical_call_params(kw))
        return f'{res}'

    @route('/voicetel/webhook/outgoing_callerid', methods=['POST'], type='http', auth='public', csrf=False)
    def outgoing_callerid_webhook(self, **kw):
        if not self.check_signature():
            return ''
        res = _webhook_env('connect.voicetel.outgoing_callerid').update_status(canonical_call_params(kw))
        return f'{res}'

    @route('/voicetel/webhook/callflow/<int:flow_id>/gather', methods=['POST'], type='http', auth='public', csrf=False)
    def gather_webhook(self, flow_id, **kw):
        if not self.check_signature():
            return INVALID
        res = _webhook_env('connect.voicetel.callflow').gather_action(flow_id, canonical_call_params(kw))
        return f'{res}'

    @route('/voicetel/webhook/agent_door/<int:exten_id>', methods=['POST'], type='http', auth='public', csrf=False)
    def agent_door_webhook(self, exten_id, **kw):
        if not self.check_signature():
            return INVALID
        exten = _webhook_env('connect.voicetel.exten').browse(exten_id).exists()
        if not exten or exten.sudo().model != AGENT:
            return INVALID
        params = canonical_call_params(kw)
        return exten._agent_door(params, answer=params.get('Digits') or '')

    @route('/voicetel/webhook/vm_recordingstatus', methods=['POST'], type='http', auth='public', csrf=False)
    def vm_recording_status_webhook(self, **kw):
        if not self.check_signature():
            return INVALID
        res = _webhook_env('connect.call').on_voicetel_vm_recording_status(canonical_call_params(kw))
        return f'{res}'

    @route('/voicetel/webhook/<string:model_name>/call_action/<int:record_id>', methods=['POST'], type='http', auth='public', csrf=False)
    def call_action_edit_webhook(self, model_name, record_id, **kw):
        if not self.check_signature():
            return INVALID
        if model_name not in ('connect.user', 'connect.voicetel.callflow'):
            return INVALID
        res = _webhook_env(model_name).voicetel_on_call_action(record_id, canonical_call_params(kw))
        return f'{res}'

    @route('/voicetel/webhook/recordingstatus', methods=['POST'], type='http', auth='public', csrf=False)
    def recording_status_webhook(self, **kw):
        if not self.check_signature():
            return ''
        res = _webhook_env('connect.recording').on_voicetel_recording_status(canonical_call_params(kw))
        return f'{res}'

    @route('/voicetel/webhook/callaction', methods=['POST'], type='http', auth='public', csrf=False)
    def call_action_webhook(self, **kw):
        if not self.check_signature():
            return INVALID
        res = _webhook_env('connect.call').on_voicetel_call_action(canonical_call_params(kw))
        return f'{res}'

    @route('/voicetel/webhook/voiceml/<int:voiceml_id>', methods=['POST'], type='http', auth='public', csrf=False)
    def voiceml_webhook(self, voiceml_id, **kw):
        if not self.check_signature():
            return INVALID
        res = _webhook_env('connect.voicetel.voiceml').browse(voiceml_id).render(canonical_call_params(kw))
        return f'{res}'

    @route('/voicetel/webhook/message', methods=['POST'], type='http', auth='public', csrf=False)
    def message_webhook(self, **kw):
        if not self.check_signature():
            return INVALID
        res = _webhook_env('connect.message').voicetel_receive(kw)
        return f'{res}'
