# -*- coding: utf-8 -*-
import json
import logging
from odoo.exceptions import AccessError, UserError
from odoo.http import request, Controller, route

logger = logging.getLogger(__name__)


class ConnectTwilioController(Controller):

    @staticmethod
    def check_signature(account_required=True):
        """Whether Twilio signed this request for the configured account.

        A request that names no account passes only when ACCOUNT_REQUIRED is
        False. One that names another account never does.
        """
        settings = request.env['connect.settings'].sudo()
        http = request.httprequest
        form = http.form
        # Twilio signs the request URL -- query string included -- plus the
        # POST body parameters. Odoo merges the query string into the route
        # kwargs, so the signature is checked over the form alone, and a
        # query parameter that repeats or shadows a form field is refused.
        if (set(http.args).intersection(form) or 'AccountSid' in http.args
                or any(len(form.getlist(key)) != 1 for key in form)):
            return False
        actual = form.get('AccountSid')
        if account_required and not actual:
            return False
        if actual and actual != settings._twilio_param('connect_twilio.account_sid', 'account_sid'):
            return False
        valid = settings._validate_twilio_request(http, form.to_dict())
        if valid and not actual:
            logger.info('Accepted a signed Twilio request that names no account: %s', http.path)
        return valid

    @staticmethod
    def _reject():
        return request.make_response('<Response><Say>Invalid Twilio request!</Say></Response>', status=403)

    @route('/twilio/webhook/domain', methods=['POST'], type='http', auth='public', csrf=False)
    def domain_webhook(self, **kw):
        if not self.check_signature():
            return self._reject()
        domain = request.env['connect.twilio.domain'].with_user(request.env.ref("connect.user_connect_webhook"))
        res = domain.route_call(kw)
        return f'{res}'

    @route('/twilio/webhook/callstatus', methods=['POST'], type='http', auth='public', csrf=False)
    def callstatus_webhook(self, **kw):
        if not self.check_signature():
            return self._reject()
        data = request.httprequest.form.to_dict()
        user = request.env.ref('connect.user_connect_webhook')
        request.env['connect.call'].with_user(user).on_call_status(data)
        return 'OK'

    @route('/twilio/webhook/usage', methods=['POST'], type='http', auth='public', csrf=False)
    def usage_webhook(self, **kw):
        settings = request.env['connect.settings'].sudo()
        if (not settings.get_param('twilio_verify_requests') or not self.check_signature()
                or request.httprequest.args):
            return self._reject()
        data = request.httprequest.form.to_dict()
        webhook = request.env.ref('connect.user_connect_webhook')
        if not request.env['connect.twilio.usage.report'].with_user(webhook).sudo()._usage_fired(data):
            return self._reject()
        return 'OK'

    def _signed_voice_data(self):
        settings = request.env['connect.settings'].sudo()
        data = request.httprequest.form.to_dict()
        if (settings.get_param('twilio_verify_requests') and self.check_signature()
                and data.get('AccountSid') and data['AccountSid'] == settings.get_param('account_sid')
                and data.get('CallSid')):
            return data

    @staticmethod
    def _signed_json(settings, maximum):
        http = request.httprequest
        if http.mimetype != 'application/json':
            return None, request.make_response('Expected JSON', status=415)
        if (http.content_length or 0) > maximum:
            return None, request.make_response('Too large', status=413)
        # Twilio signs the URL including bodySHA256. Validate the original
        # JSON bytes before parsing, never Odoo's merged route parameters.
        hashes = http.args.getlist('bodySHA256')
        if len(hashes) != 1 or len(hashes[0]) != 64:
            return None, request.make_response('Forbidden', status=403)
        try:
            body = http.get_data()
            if len(body) > maximum:
                return None, request.make_response('Too large', status=413)
            raw = body.decode('utf-8')
            if not settings._validate_twilio_request(http, raw):
                return None, request.make_response('Forbidden', status=403)
            data = json.loads(raw)
        except (ValueError, RecursionError):
            return None, request.make_response('Invalid JSON', status=400)
        return data, None

    @route('/twilio/webhook/live/<int:session_id>', methods=['POST'], type='http', auth='public', csrf=False)
    def live_voice(self, session_id, **kw):
        http = request.httprequest
        settings = request.env['connect.settings'].sudo()
        if (http.args or not settings.get_param('twilio_verify_requests') or not self.check_signature()):
            return request.make_response('Forbidden', status=403)
        if (http.content_length or 0) > 131072:
            return request.make_response('Too large', status=413)
        session = request.env['connect.twilio.voice.session'].with_user(
            request.env.ref('connect.user_connect_webhook')).sudo().browse(session_id).exists()
        try:
            with request.env.cr.savepoint():
                session._receive(http.form)
        except AccessError:
            return request.make_response('Forbidden', status=403)
        except UserError:
            return request.make_response('Invalid event', status=400)
        return 'OK'

    @route('/twilio/webhook/streams/<int:stream_id>', methods=['POST'], type='http', auth='public', csrf=False)
    def event_stream_webhook(self, stream_id, **kw):
        settings = request.env['connect.settings'].sudo()
        if (not settings.get_param('twilio_verify_requests')
                or set(request.httprequest.args) != {'bodySHA256'}):
            return request.make_response('Forbidden', status=403)
        data, error = self._signed_json(settings, 2 * 1024 * 1024)
        if error is not None:
            return error
        user = request.env.ref('connect.user_connect_webhook')
        stream = request.env['connect.twilio.event.stream'].with_user(user).sudo().browse(stream_id).exists()
        try:
            with request.env.cr.savepoint():
                stream._receive(data)
        except AccessError:
            return request.make_response('Forbidden', status=403)
        except UserError:
            return request.make_response('Invalid event', status=400)
        return 'OK'

    @route('/twilio/webhook/batch_transcription', methods=['POST'], type='http', auth='public', csrf=False)
    def batch_transcription(self, **kw):
        settings = request.env['connect.settings'].sudo()
        if not settings.get_param('twilio_verify_requests'):
            return request.make_response('Forbidden', status=403)
        data, error = self._signed_json(settings, 1024 * 1024)
        if error is not None:
            return error
        if not isinstance(data, dict) or data.get('accountId') != settings.get_param('account_sid'):
            return request.make_response('Forbidden', status=403)
        user = request.env.ref('connect.user_connect_webhook')
        try:
            with request.env.cr.savepoint():
                accepted = request.env['connect.recording'].with_user(user).sudo()._twilio_batch_callback(data)
        except UserError:
            return request.make_response('Unmatched transcription', status=400)
        if accepted is None:
            return request.make_response('Recording not ready', status=503)
        if not accepted:
            return request.make_response('Unknown transcription', status=400)
        return 'OK'

    @route('/twilio/webhook/link_event', methods=['POST'], type='http', auth='public', csrf=False)
    def link_event_webhook(self, **kw):
        settings = request.env['connect.settings'].sudo()
        if not settings.get_param('twilio_verify_requests'):
            return request.make_response('Forbidden', status=403)
        data, error = self._signed_json(settings, 65536)
        if error is not None:
            return error
        if not isinstance(data, dict) or data.get('account_sid') != settings.get_param('account_sid'):
            return request.make_response('Forbidden', status=403)
        if not request.env['connect.twilio.message.event'].sudo()._ingest_link(data):
            return request.make_response('Invalid link event', status=400)
        return 'OK'

    @route('/twilio/webhook/voice_message', methods=['POST'], type='http', auth='public', csrf=False)
    def voice_message_webhook(self, **kw):
        settings = request.env['connect.settings'].sudo()
        if not settings.get_param('twilio_verify_requests') or not settings.get_param('twilio_sdk_messages'):
            return request.make_response('Forbidden', status=403)
        data, error = self._signed_json(settings, 16384)
        if error is not None:
            return error
        if (not isinstance(data, dict) or not data.get('AccountSid')
                or data['AccountSid'] != settings.get_param('account_sid')):
            return request.make_response('Forbidden', status=403)
        user = request.env.ref('connect.user_connect_webhook')
        if not request.env['connect.channel'].with_user(user).sudo()._twilio_voice_receipt(data):
            return request.make_response('Invalid SDK acknowledgement', status=400)
        return 'OK'

    @route('/twilio/webhook/amd', methods=['POST'], type='http', auth='public', csrf=False)
    def amd_webhook(self, **kw):
        data = self._signed_voice_data()
        if not data:
            return request.make_response('Forbidden', status=403)
        user = request.env.ref('connect.user_connect_webhook')
        if not request.env['connect.channel'].with_user(user).sudo()._twilio_amd(data):
            return request.make_response('Invalid result', status=400)
        return 'OK'

    @route('/twilio/webhook/callflow/<int:flow_id>/manager', methods=['POST'],
           type='http', auth='public', csrf=False)
    def manager_webhook(self, flow_id, **kw):
        data = self._signed_voice_data()
        if not data:
            return request.make_response('Forbidden', status=403)
        user = request.env.ref('connect.user_connect_webhook')
        flow = request.env['connect.twilio.callflow'].with_user(user).sudo().browse(flow_id).exists()
        if not flow:
            return request.not_found()
        return request.make_response(str(flow._manager_result(data)), headers=[('Content-Type', 'text/xml')])

    @route(['/twilio/webhook/conference/<int:room_id>/<string:action>',
            '/twilio/webhook/conference/<int:room_id>/<string:action>/<int:leg_id>'],
           methods=['POST'], type='http', auth='public', csrf=False)
    def conference_webhook(self, room_id, action, leg_id=None, **kw):
        # A conference start/end event and a recording need no CallSid.
        settings = request.env['connect.settings'].sudo()
        data = request.httprequest.form.to_dict()
        if (not settings.get_param('twilio_verify_requests') or not self.check_signature()
                or not data.get('AccountSid') or data['AccountSid'] != settings.get_param('account_sid')):
            return request.make_response('Forbidden', status=403)
        room = request.env['connect.twilio.conference'].with_user(
            request.env.ref('connect.user_connect_webhook')).sudo().browse(room_id).exists()
        if not room or room.account_sid != data['AccountSid']:
            return request.not_found()
        if action == 'event' and not leg_id:
            accepted = room._event(data)
        elif action == 'leg' and leg_id:
            leg = room.leg_ids.filtered(lambda line: line.id == leg_id)
            accepted = leg and room._leg_status(leg, data)
        elif action == 'recording' and not leg_id:
            accepted = room._recording_event(data)
        else:
            return request.not_found()
        if not accepted:
            return request.make_response('Rejected', status=403)
        return 'OK'

    @route('/twilio/webhook/number', methods=['POST'], type='http', auth='public', csrf=False)
    def number_webhook(self, **kw):
        if not self.check_signature():
            return self._reject()
        data = request.httprequest.form.to_dict()
        res = request.env['connect.twilio.number'].with_user(
            request.env.ref("connect.user_connect_webhook")).route_call(data)
        return f'{res}'

    @route('/twilio/webhook/outgoing_callerid', methods=['POST'], type='http', auth='public', csrf=False)
    def outgoing_callerid_webhook(self, **kw):
        if not self.check_signature():
            return self._reject()
        env = request.env
        outgoing_callerid = env['connect.twilio.outgoing_callerid'].with_user(env.ref("connect.user_connect_webhook"))
        res = outgoing_callerid.update_status(request.httprequest.form.to_dict())
        return f'{res}'

    @route('/twilio/webhook/callflow/<int:flow_id>/gather', methods=['POST'], type='http', auth='public', csrf=False)
    def gather_webhook(self, flow_id, **kw):
        if not self.check_signature():
            return self._reject()
        callflow = request.env['connect.twilio.callflow'].with_user(request.env.ref("connect.user_connect_webhook"))
        res = callflow.gather_action(flow_id, kw)
        return f'{res}'

    @route('/twilio/webhook/vm_recordingstatus', methods=['POST'], type='http', auth='public', csrf=False)
    def vm_recording_status_webhook(self, **kw):
        if not self.check_signature():
            return self._reject()
        call = request.env['connect.call'].with_user(request.env.ref("connect.user_connect_webhook"))
        return self._recording_completion(call.on_vm_recording_status)

    @staticmethod
    def _recording_completion(handler):
        try:
            with request.env.cr.savepoint():
                handler(request.httprequest.form.to_dict())
        except UserError:
            return request.make_response('Recording unavailable', status=503)
        return 'OK'

    # Old model names may still arrive from in-flight calls or stale voice
    # URLs cached on the Twilio side after the provider-separation rename.
    LEGACY_CALL_ACTION_MODELS = {
        'connect.callflow': 'connect.twilio.callflow',
    }

    @route('/twilio/webhook/<string:model_name>/call_action/<int:record_id>', methods=['POST'], type='http', auth='public', csrf=False)
    def call_action_edit_webhook(self, model_name, record_id, **kw):
        if not self.check_signature():
            return self._reject()
        model_name = self.LEGACY_CALL_ACTION_MODELS.get(model_name, model_name)
        if model_name not in ('connect.twilio.callflow', 'connect.user'):
            return '<Response><Hangup/></Response>'
        model = request.env[model_name].with_user(request.env.ref("connect.user_connect_webhook"))
        res = model.on_call_action(record_id, kw)
        return f'{res}'

    @route('/twilio/webhook/recordingstatus', methods=['POST'], type='http', auth='public', csrf=False)
    def recording_status_webhook(self, **kw):
        if not self.check_signature():
            return self._reject()
        recording = request.env['connect.recording'].with_user(request.env.ref("connect.user_connect_webhook"))
        return self._recording_completion(recording.on_recording_status)

    @route('/twilio/webhook/callaction', methods=['POST'], type='http', auth='public', csrf=False)
    def call_action_webhook(self, **kw):
        if not self.check_signature():
            return self._reject()
        call = request.env['connect.call'].with_user(request.env.ref("connect.user_connect_webhook"))
        res = call.on_call_action(kw)
        return f'{res}'

    @route('/twilio/webhook/twiml/<int:twiml_id>', methods=['POST'], type='http', auth='public', csrf=False)
    def twiml_webhook(self, twiml_id, **kw):
        if not self.check_signature():
            return self._reject()
        twiml = request.env['connect.twilio.twiml'].with_user(request.env.ref("connect.user_connect_webhook"))
        res = twiml.browse(twiml_id).render(kw)
        return f'{res}'

    @route('/twilio/webhook/message', methods=['POST'], type='http', auth='public', csrf=False)
    def message_webhook(self, **kw):
        if not self.check_signature():
            return self._reject()
        message = request.env['connect.message'].with_user(request.env.ref("connect.user_connect_webhook"))
        res = message._receive_twilio(
            request.httprequest.form.to_dict(),
            verified=request.env['connect.settings'].sudo().get_param('twilio_verify_requests'))
        return f'{res}'

    @route('/twilio/webhook/message_status', methods=['POST'], type='http', auth='public', csrf=False)
    def message_status_webhook(self, **kw):
        if not self.check_signature():
            return self._reject()
        request.env['connect.twilio.message.event'].sudo()._ingest(
            request.httprequest.form.to_dict(),
            verified=request.env['connect.settings'].sudo().get_param('twilio_verify_requests'))
        return 'OK'
