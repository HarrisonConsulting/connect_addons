import logging
from urllib.parse import urljoin
from odoo import models, fields, api
from twilio.twiml.voice_response import Client, Dial, VoiceResponse
from odoo.addons.connect.models.settings import format_connect_response, debug, strip_number
from odoo.addons.connect_twilio.models.twilio_api import RETRY
from odoo.addons.connect_twilio.models.twiml import pretty_xml

logger = logging.getLogger(__name__)

AUTO_ANSWER_HEADERS = [
    ('X-AUTOANSWER=TRUE', 'X-AUTOANSWER=TRUE'),
    ('Call-Info=answer-after%3D0', 'Call-Info=answer-after=0'),
    ('Call-Info=Auto%20Answer', 'Call-Info=Auto Answer'),
]


class ConnectUser(models.Model):
    _inherit = 'connect.user'

    auto_answer_header = fields.Selection(AUTO_ANSWER_HEADERS,
        help="SIP header that tells this user's desk phone to answer by itself.")
    fallback_destination = fields.Selection([
        ('mobile', 'Mobile'),
        # ('exten', 'Extension')
    ], help='Where calls go when this user does not answer.')
    fallback_destination_mobile = fields.Char('Mobile Phone',
        help='Mobile number calls go to when this user does not answer.')
    fallback_destination_exten = fields.Many2one(
        'connect.twilio.exten',
        help='Extension to dial when this user is unreachable on their primary destination.',
    )


    def render_fallback_destination(self, response, request, params ):
        if self.fallback_destination:
            api_url = self.env['connect.settings'].sudo().get_param('api_url')
            record_status_url = urljoin(api_url, 'twilio/webhook/recordingstatus#' + RETRY.lstrip('&'))
            status_url = urljoin(api_url, 'twilio/webhook/callstatus')
            dial_action_url = urljoin(api_url, 'twilio/webhook/connect.user/call_action/{}'.format(self.id))
            if self.fallback_destination == 'mobile':
                dial_mobile_kwargs = {
                    'timeout': 60,
                    # Dial out using user's personal callerid number.
                    'callerId': self.outgoing_callerid.number,
                }
                if params.get('dial_action_url'):
                    dial_mobile_kwargs['action'] = params['dial_action_url']
                else:
                    dial_mobile_kwargs['action'] = dial_action_url
                if self.record_calls:
                    dial_mobile_kwargs.update({
                        'recordingStatusCallback': record_status_url,
                        'record': 'record-from-answer-dual'
                    })
                # Clean the number.
                dial = Dial('+{}'.format(strip_number(
                    self.fallback_destination_mobile)), **dial_mobile_kwargs)
                self.tts_system_message(response, 'system.connecting')
                response.append(dial)
            elif self.fallback_destination == 'exten':
                raise Exception('Not implemented')

    @api.onchange
    def _set_fallback_destination_mobile(self):
        # Set user's mobile by default.
        if self.fallback_destination == 'mobile' and not self.fallback_destination_mobile:
            self.fallback_destination_mobile = self.user.partner_id.mobile

    @api.constrains('fallback_destination')
    def _manage_voicemail_callflow(self):
        if self.fallback_destination:
            if not self.env['connect.twilio.user_callflow'].search(
                    [('user', '=', self.id), ('callflow_type', '=', 'fallback_destination')]):
                self.env['connect.twilio.user_callflow'].create({
                    'user': self.id,
                    'prio': 5,
                    'callflow_type': 'fallback_destination',
                    'method': 'render_fallback_destination'
                })
        else:
            self.env['connect.twilio.user_callflow'].search(
                [('user', '=', self.id), ('callflow_type', '=', 'fallback_destination')]).unlink()

