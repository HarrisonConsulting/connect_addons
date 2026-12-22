from odoo import models, api, fields
from odoo.addons.connect.models.settings import debug
from twilio.twiml.voice_response import Gather, VoiceResponse, Say, Client, Sip, Dial
from urllib.parse import urljoin

class CallFlow(models.Model):
    _inherit = 'connect.twilio.callflow'

    ring_contact_manager = fields.Boolean(string='Connect to Manager', default=False,
        help="Ring the caller's account manager first when the caller is a known contact.")
    ring_contact_manager_timeout = fields.Integer(string='Connect Timeout', default=15, required=True,
        help='Seconds to ring the account manager before the call flow continues.')
    ring_contact_manager_prompt= fields.Text(string='Connect Manager Prompt',
        default='Please wait while I connect you to your account manager...',
        help='If not set the caller will hear a standard ringing tone.')


    def render(self, request={}, params={}):
        if self.ring_contact_manager and not params.get('no_ring_contact_manager'):
            response = self.render_ring_contact_manager(request, params=params)
            return response
        else:
            return super(CallFlow, self).render(request, params)

    def render_ring_contact_manager(self, request, params={}):
        self.ensure_one()
        api_url = self.env['connect.settings'].sudo().get_param('api_url')
        voicemail_record_status_url = urljoin(api_url, 'twilio/webhook/vm_recordingstatus')
        status_url = urljoin(api_url, 'twilio/webhook/callstatus')
        action_url = urljoin(api_url, 'twilio/webhook/connect_callflow_ring_contact_manager_action/{}'.format(self.id))
        record_status_url = urljoin(api_url, 'twilio/webhook/recordingstatus')
        invalid_input = params.get('invalid_input')
        response = VoiceResponse()
        # Check the partner by number
        partner = self.env['res.partner'].get_partner_by_number(request['Caller'])
        if not (partner and partner.user_id):
            debug(self, 'Contact Manager for number {} not found.'.format(request['Caller']))
            return super(CallFlow, self).render(request, params)
        else:
            debug(self, 'Found partner {}[{}] for number {}.'.format(partner.name, partner.id, request['Caller']))
        # Check partner's PBX user.
        connect_user = partner.user_id.connect_user
        if not connect_user:
            debug(self, 'Connect User for Sale Manager {}[{}] is not configured.'.format(
                partner.user_id.name, partner.user_id.id))
            return super(CallFlow, self).render(request, params)
        # Render connect user
        debug(self, 'Connect caller to Manager {}[{}].'.format(partner.user_id.name, partner.user_id.id))
        return connect_user.render(request, params={'dial_action_url': action_url})
        return response

    def on_ring_contact_manager_action(self, flow_id, request):
        if request['DialCallStatus'] != 'completed':
            debug(self, 'Contact Manager dial status: {}, fallback on the callflow.'.format(request['DialCallStatus'] ))
            return self.browse(flow_id).render(request, params={'no_ring_contact_manager': True})
        else:
            debug(self, 'Contact Manager successfully answered the call. Hangup.')
            response = VoiceResponse()
            response.hangup()
            return response