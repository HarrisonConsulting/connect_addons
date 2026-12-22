import logging

from odoo.http import request, Controller, route
from odoo.addons.connect_twilio.controllers.twilio_webhooks import ConnectTwilioController

logger = logging.getLogger(__name__)


class ConnectEEController(ConnectTwilioController):

    @route('/twilio/webhook/connect_callflow_ring_contact_manager_action/<int:record_id>', methods=['POST'], type='http', auth='public', csrf=False)
    def callflow_ring_contact_manager_action(self, record_id, **kw):
        if not self.check_signature():
            return '<Response><Say>Invalid Twilio request!</Say></Response>'
        try:
            model = request.env['connect.twilio.callflow'].with_user(request.env.ref("connect.user_connect_webhook"))
            res = model.on_ring_contact_manager_action(record_id, kw)
            return f'{res}'
        except Exception:
            logger.exception('callflow_ring_contact_manager_action failed for record_id=%s CallSid=%s',
                             record_id, kw.get('CallSid'))
            return '<Response><Say>A system error occurred.</Say><Hangup/></Response>'