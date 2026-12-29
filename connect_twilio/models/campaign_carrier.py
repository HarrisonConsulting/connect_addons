# -*- coding: utf-8 -*-
"""The Twilio side of a campaign: the markup a contact hears, the call that
reaches them, and the status and keypress callbacks."""

import json
import logging
import traceback
from datetime import timedelta
from urllib.parse import urljoin
from xml.etree import ElementTree

from requests.exceptions import ConnectionError as RequestsConnectionError, ConnectTimeout
from twilio.base.exceptions import TwilioRestException
from twilio.twiml.voice_response import Gather, VoiceResponse
from urllib3.exceptions import NewConnectionError

from odoo import api, fields, models

from odoo.addons.connect.models.callout.callout import UNCONFIRMED, PromptMissing
from odoo.addons.connect.models.settings import strip_number, debug
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry
from odoo.addons.connect.tools.contact_contract import ContactRefused

from .twilio_api import RETRY

logger = logging.getLogger(__name__)

ENDED = ('busy', 'completed', 'no-answer', 'failed', 'canceled')
# What the call came to before it ended, kept over how it ended.
KEPT = ('not-validated', 'blocked')
# A call without a report for this long is looked up at Twilio.
SILENCE = timedelta(minutes=5)


def not_placed(error):
    """Whether ERROR proves that Twilio placed no call: it refused, or was never reached."""
    if isinstance(error, TwilioRestException):
        return 400 <= (error.status or 0) < 500 and error.status != 408
    if isinstance(error, RequestsConnectionError) and error.args:
        return isinstance(error, ConnectTimeout) or isinstance(
            getattr(error.args[0], 'reason', None), NewConnectionError)
    return isinstance(error, (ConnectTimeout, ConnectionRefusedError))


class CallOutChoice(models.Model):
    _inherit = 'connect.callout_choice'

    twiml = fields.Many2one('connect.twilio.twiml', help="TwiML script to execute when this choice is selected.")


class CalloutContact(models.Model):
    _inherit = 'connect.callout_contact'

    def _end_call(self, status):
        """The call ended as STATUS, and Twilio's report of it did not arrive."""
        self.ensure_one()
        self.write({'in_call': False, 'status': self.status if self.status in KEPT else status})


class CallOut(models.Model):
    _inherit = 'connect.callout'

    outgoing_callerid = fields.Many2one(
        'connect.twilio.outgoing_callerid',
        ondelete='restrict',
        domain=['|', ('status', '=', 'validated'), ('callerid_type', '=', 'number')],
        help="The validated outgoing telephone number displayed on the recipient's Caller ID.")

    @api.private
    def render(self, request={}, params={}):
        """Render the TwiML Twilio executes when the contact answers.

        Two modes driven by gather_input:
          - True  (prompt mode): message plays inside a <Gather> window
            which waits for DTMF/speech; Twilio POSTs the result to
            /twilio/webhook/calloutaction (or fires actionOnEmptyResult
            on timeout). on_callout_action plays closing_audio_id and
            handles stop/skip/twiml-delegation choices.
          - False (announcement mode): message plays, then closing plays,
            then hangup. No Gather means no DTMF wait (eliminating the
            gather_timeout tail of silence operators used to hear) and
            no action webhook fires — everything gated on on_callout_action
            is gather-semantics (choice matching, validate_answer, choice
            digit recording) and is a no-op here by definition.

        on_callout_status still fires on Twilio CallStatus events in both
        modes and drives the campaign dialer.

        Raises PromptMissing when a disclosure, a notice or the message
        cannot be played: such a call is not placed.
        """
        self.ensure_one()
        response = VoiceResponse()
        self._twilio_preamble(response)
        if self.gather_input:
            get_param = self.env['connect.settings'].sudo().get_param
            gather_action_url = urljoin(
                get_param('api_url'), 'twilio/webhook/calloutaction')
            gather = Gather(
                action=gather_action_url,
                method='POST',
                numDigits=str(self.gather_digits),
                input=self.gather_input_type,
                actionOnEmptyResult=True,
                timeout=self.gather_timeout,
            )
            self.get_prompt_message(gather)
            response.append(gather)
        else:
            self.get_prompt_message(response)
            if self._has_closing_prompt():
                self.get_closing_message(response)
            response.hangup()
        return response

    def _twilio_originate_call(self, contact):
        self.ensure_one()
        self._ensure_prompts_cached()
        number = strip_number(contact.phone_number)
        client = self.env['connect.settings'].get_client()
        get_param = self.env['connect.settings'].sudo().get_param
        callerId = self.outgoing_callerid.number or self.caller_id_number or self.env['connect.twilio.outgoing_callerid'].search(
            [('is_default', '=', True)], limit=1).number
        if not callerId:
            self.sudo().create_log_message(
                'Callout CallerID number not set / Default CallerID number not set.')
            return False
        api_url = get_param('api_url')
        # A report that could not be taken is sent again: without it the contact keeps its line.
        status_url = urljoin(api_url, 'twilio/webhook/calloutstatus') + '#' + RETRY.lstrip('&')
        # Check if it has a test number.
        if self.test_to:
            number = self.test_to
        try:
            twiml = self.render()
            ElementTree.fromstring(str(twiml))
        except PromptMissing as missing:
            return self._hold_contact(contact, number, str(missing))
        except ElementTree.ParseError:
            return self._hold_contact(contact, number, 'A text of the call contains a character that cannot be spoken.')
        gate = self.env['connect.contact.gate']
        asked = False
        try:
            with gate._ai_call_admission(
                    number, partner=contact.partner or None, res_model='connect.callout',
                    res_id=self.id, category=self.contact_category, company=self._ai_company(),
                    origin_key='connect_callout', raising=False) as decision:
                if decision['verdict'] != 'allow':
                    return self._block_contact(contact, number, decision)
                asked = True
                call = client.calls.create(
                    timeout=self.dial_timeout,
                    twiml=twiml,
                    to=number,
                    from_=callerId,
                    status_callback=status_url,
                    # record=record, recording_channels='dual',
                    status_callback_event=['answered', 'completed'],
                    status_callback_method='POST'
                )
        except ContactRefused as refused:
            return self._block_contact(contact, number, refused.decision)
        except Exception as error:
            # Not replayed once Twilio was asked: starting over could dial the person again.
            if not asked:
                raise
            reason = (getattr(error, 'msg', '') or str(error))[:255]
            if not_placed(error):
                error_msg = 'Twilio did not place the call to {}: {}'.format(number, reason)
                contact._attempted(status='failed', error_message=reason, call_sid=False)
            else:
                error_msg = 'Twilio did not say whether it placed the call to {}: {}'.format(number, reason)
                contact._attempted(status=UNCONFIRMED, error_message=reason, call_sid=False)
            logger.error(error_msg)
            self.sudo().create_log_message(error_msg)
            return False
        contact._attempted(call_sid=call.sid, in_call=True, status='queued', error_message=False)

    def _refresh_lost_calls(self):
        super()._refresh_lost_calls()
        silent = self._in_flight_contacts().filtered(
            lambda contact: contact.write_date < fields.Datetime.now() - SILENCE)
        if not silent or self._carrier_provider() != 'twilio':
            return
        client = self.env['connect.settings'].get_client()
        for contact in silent:
            try:
                status = client.calls(contact.call_sid).fetch().status
            except TwilioRestException as error:
                # Twilio keeps no trace of the call, so it is not up.
                status = 'failed' if error.status == 404 else None
            except Exception as error:
                # Not replayed: only the carrier is read here, and the line stays taken.
                logger.warning('Callout %s: a silent call could not be looked up (%s)', self.id, type(error).__name__)
                status = None
            if status in ENDED:
                contact._end_call(status)

    @api.model
    def _await_sweeps(self):
        """Wait for the sweeps that are dialling now.

        Twilio can report a call before the sweep that placed it has committed
        its reference. The database refuses this once such a sweep commits, and
        the report starts over and finds the contact.
        """
        self.env.cr.execute(
            "SELECT id FROM connect_callout WHERE status NOT IN ('done', 'cancelled') FOR SHARE")

    @api.model
    def _called_contact(self, params):
        """The contact of the call Twilio reports on, waiting for the call to be saved.

        A call whose placing was never confirmed has no reference here. When
        the number called leaves one contact only, the report confirms its call.
        """
        Contact = self.env['connect.callout_contact'].sudo()
        contact = Contact.search([('call_sid', '=', params.get('CallSid'))])
        if contact or not params.get('CallSid'):
            return contact
        self._await_sweeps()
        contact = self._unconfirmed_contacts(params)
        if len(contact) != 1:
            return Contact
        contact.write({'call_sid': params['CallSid'], 'in_call': True, 'status': 'queued', 'error_message': False})
        return contact

    @api.model
    def _unconfirmed_contacts(self, params):
        """Contacts the call Twilio reports on may belong to, by the number called."""
        called = strip_number(params.get('To') or '')
        return self.env['connect.callout_contact'].sudo().search([('status', '=', UNCONFIRMED)]).filtered(
            lambda contact: called and strip_number(contact.callout.test_to or contact.phone_number) == called)

    @api.model
    def _take_opt_out(self, contact, digits):
        """Put CONTACT on the do-not-call list when DIGITS is an opt-out choice of its campaign."""
        if not digits or digits not in contact.callout.choices.filtered('opt_out').mapped('choice_digits'):
            return
        recorded = contact._record_opt_out()
        contact.skip = True
        contact.callout.sudo().create_log_message(
            'Contact number {} opted out and {}'.format(
                contact.phone_number,
                'is on the do-not-call list' if recorded
                else 'could not be put on the do-not-call list yet; it is retried each time the campaign dials'))

    @api.private
    @api.model
    def on_callout_status(self, params):
        placed = 0
        try:
            debug(self, 'On callout status: %s' % json.dumps(params, indent=2))
            contact = self._called_contact(params)
            if not contact:
                logger.error('Cannot find contact by call sid: %s', params.get('CallSid'))
                return False
            callout = contact.callout
            if not contact.in_call and params.get('CallStatus') not in ENDED:
                # The call has ended; a report of its answer comes late.
                return True
            if params.get('CallStatus') == 'in-progress':
                decision = self.env['connect.call']._ai_answer_recheck(
                    params.get('CallSid'), contact.phone_number if not callout.test_to else callout.test_to,
                    partner=contact.partner, res_model='connect.callout', res_id=callout.id,
                    category=callout.contact_category, company=callout._ai_company(),
                    origin_key='connect_callout')
                if decision['verdict'] != 'allow':
                    callout._block_contact(contact, contact.phone_number, decision)
                    self.env['connect.settings'].connect_reload_view('connect.callout')
                    return True
            data = {
                'status': params.get('CallStatus'),
                'call_duration': params.get('CallDuration'),
                'error_message': params.get('ErrorMessage'),
            }
            # Keep a not-validated or blocked status.
            if contact.status in KEPT:
                data['status'] = contact.status
            if contact.status == 'blocked':
                data.pop('error_message')
            if params.get('CallStatus') in ENDED:
                data['in_call'] = False
            contact.write(data)
            callout.create_log_message(
                'Number: {} CallStatus: {}'.format(
                    contact.phone_number, params.get('CallStatus'))
            )
            # Check if we have more contacts to dial. A slot just freed up —
            # refill up to max_concurrent_calls. When this is the last in-flight
            # call and no queued contacts remain, _dial_up_to_cap marks the
            # campaign done.
            if params.get('CallStatus') in ENDED:
                if callout.status == 'running':
                    placed = callout._dial_up_to_cap()
            self.env['connect.settings'].connect_reload_view('connect.callout')
            return True
        except Exception as error:
            # Not replayed: once a call was placed, starting over would dial it again.
            if not placed:
                reraise_if_concurrency_retry(error)
            logger.error(
                'on_callout_status failed for CallSid=%s\n%s',
                params.get('CallSid'), traceback.format_exc())
            return False

    @api.private
    @api.model
    def on_callout_action(self, params):
        debug(self, 'On callout action: %s' % json.dumps(params, indent=2))
        contact = self._called_contact(params)
        if not contact:
            # Which contact this is stays open, but an opt-out counts for each of them.
            for unconfirmed in self._unconfirmed_contacts(params):
                self._take_opt_out(unconfirmed, params.get('Digits'))
            logger.error('Cannot find contact by call sid: %s', params.get('CallSid'))
            response = VoiceResponse()
            self._twilio_system_message(response, 'error.no_contact')
            response.hangup()
            return response
        response = VoiceResponse()
        if contact.callout._has_closing_prompt():
            contact.callout.get_closing_message(response)
        response.hangup()
        contact.choice_digits = params.get('Digits')
        contact.callout.sudo().create_log_message(
            'Number: {} ChoiceDigits: {}'.format(
                contact.phone_number, params.get('Digits'))
        )
        # Check if this is a stop choice.
        stop_choices = contact.callout.choices.filtered(lambda x: x.stop == True).mapped('choice_digits')
        if params.get('Digits') and params.get('Digits') in stop_choices:
            contact.callout.sudo().create_log_message(
                'Contact number {} made a stop choice'.format(contact.phone_number))
            debug(self, 'Contact choice %s made stop of callout.' % params.get('Digits'))
            contact.callout.status = 'done'
        # Check if this is an opt-out choice: the number goes on the
        # do-not-call list now.
        self._take_opt_out(contact, params.get('Digits'))
        # Check if this is a skip choice.
        skip_choices = contact.callout.choices.filtered(lambda x: x.skip == True).mapped('choice_digits')
        if params.get('Digits') and params.get('Digits') in skip_choices:
            contact.callout.sudo().create_log_message(
                'Contact number {} made a skip choice'.format(contact.phone_number))
            debug(self, 'Contact choice %s made a skip.' % params.get('Digits'))
            contact.skip = True
        # Call TwiML
        choice = contact.callout.choices.filtered(lambda x: x.choice_digits == params.get('Digits'))
        if choice and choice.twiml:
            try:
                return choice.twiml.render(
                    request=params, params={
                        'contact': contact,
                    }
                )
            except Exception as error:
                reraise_if_concurrency_retry(error)
                logger.exception('TwiML choice error:')
                response = VoiceResponse()
                self._twilio_system_message(response, 'error.choice_error')
                return response
        # Check if there was no choice but validate answer is set.
        if not params.get('Digits') and contact.validate_answer:
            # Reset contact status to not validated.
            contact.status = 'not-validated'
        elif params.get('Digits') and contact.status == 'not-validated':
            # Reset last call status.
            contact.status = 'received-input'
        return response

    def _twilio_preamble(self, response):
        """What the contact hears before the campaign message; an audio library adds the disclosures."""
        return response

    def _twilio_system_message(self, response, key):
        if hasattr(self, 'tts_system_message'):
            return self.tts_system_message(response, key)
        response.say('A system error occurred.')
        return response
