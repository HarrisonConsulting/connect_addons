# -*- coding: utf-8 -*

import logging

from odoo.http import request, Controller, route

from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry
from odoo.addons.connect_twilio.models.campaign_carrier import OptOutNotSaved

logger = logging.getLogger(__name__)


class ConnectCalloutController(Controller):

    @staticmethod
    def check_signature(kw):
        settings = request.env['connect.settings'].sudo()
        # Twilio signs the URL (query string included) plus the POST body;
        # the merged route kwargs would count query parameters twice.
        return settings._validate_twilio_request(
            request.httprequest, request.httprequest.form.to_dict())

    @route('/twilio/webhook/calloutstatus', methods=['POST'], type='http', auth='public', csrf=False)
    def callout_status_webhook(self, **kw):
        if not self.check_signature(kw):
            return False
        try:
            callout = request.env['connect.callout'].with_user(request.env.ref("connect.user_connect_webhook"))
            res = callout.on_callout_status(kw)
            return f'{res}'
        except Exception as error:
            reraise_if_concurrency_retry(error)
            logger.exception('callout_status_webhook failed for CallSid=%s', kw.get('CallSid'))
            return '<Response/>'

    @route('/twilio/webhook/calloutaction', methods=['POST'], type='http', auth='public', csrf=False)
    def callout_action_webhook(self, **kw):
        if not self.check_signature(kw):
            return '<Response><Say>Invalid Twilio request!</Say></Response>'
        try:
            callout = request.env['connect.callout'].with_user(request.env.ref("connect.user_connect_webhook"))
            res = callout.on_callout_action(kw)
            return f'{res}'
        except OptOutNotSaved:
            logger.exception('An opt-out was not saved; Twilio is asked to send it again.')
            return request.make_response('Opt-out not saved', status=503)
        except Exception as error:
            reraise_if_concurrency_retry(error)
            logger.exception('callout_action_webhook failed for CallSid=%s', kw.get('CallSid'))
            return '<Response><Say>A system error occurred.</Say><Hangup/></Response>'
