# -*- coding: utf-8 -*-
"""The Twilio side of a campaign: the markup a contact hears, the call that
reaches them, and the status and keypress callbacks."""

import json
import logging
import traceback
from urllib.parse import urlencode, urljoin
from uuid import uuid4
from xml.etree import ElementTree

from requests.exceptions import ConnectionError as RequestsConnectionError, ConnectTimeout
from twilio.base.exceptions import TwilioRestException
from twilio.twiml.voice_response import Gather, VoiceResponse
from urllib3.exceptions import NewConnectionError

from odoo import _, api, fields, models

from odoo.addons.connect.models.callout.callout import PromptMissing
from odoo.addons.connect.models.settings import strip_number, debug
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry
from odoo.addons.connect.tools.contact_contract import ContactRefused, normalize_destination

from .twilio_api import RETRY

logger = logging.getLogger(__name__)

ENDED = ('busy', 'completed', 'no-answer', 'failed', 'canceled')
# What the call came to before it ended, kept over how it ended.
KEPT = ('not-validated', 'blocked')


# Refusals that every other call would meet as well: the account is not
# active, signed in, allowed or within its limits, or the caller ID is not its own.
ACCOUNT_REFUSALS = (10001, 10002, 10004, 20003, 20005, 20006, 20008, 20403, 20429, 21210, 21212, 21213)
# Refusals of the one number that was called.
NUMBER_REFUSALS = (13227, 21203, 21211, 21214, 21215, 21216, 21217, 21219)


class OptOutNotSaved(Exception):
    """No record keeps this opt-out, so Twilio has to send it again."""


def not_placed(error):
    """Whether ERROR proves that Twilio placed no call: it refused, or was never reached."""
    if isinstance(error, TwilioRestException):
        return 400 <= (error.status or 0) < 500 and error.status != 408
    if isinstance(error, RequestsConnectionError) and error.args:
        return isinstance(error, ConnectTimeout) or isinstance(
            getattr(error.args[0], 'reason', None), NewConnectionError)
    return isinstance(error, (ConnectTimeout, ConnectionRefusedError))


def refuses_every_call(error):
    """Whether Twilio refused the account or its caller ID, not the number that was called."""
    return isinstance(error, TwilioRestException) and error.code not in NUMBER_REFUSALS and (
        error.code in ACCOUNT_REFUSALS or error.status in (401, 403, 429))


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
            gather = Gather(
                action=self._twilio_callback_url('calloutaction', self.env.context.get('callout_attempt')),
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

    def _twilio_callback_url(self, route, attempt_ref=None):
        """Where Twilio sends ROUTE's requests for one attempt to call a contact.

        The address names the campaign and the attempt, so a request finds its
        contact before the call's reference is saved and never finds another
        attempt's. One that could not be taken is sent again.
        """
        url = urljoin(self.env['connect.settings'].sudo().get_param('api_url'), 'twilio/webhook/' + route)
        if attempt_ref:
            url += '?' + urlencode({'campaign': self.id, 'attempt': attempt_ref})
        return url + '#' + RETRY.lstrip('&')

    def _twilio_originate_call(self, contact):
        self.ensure_one()
        self._ensure_prompts_cached()
        number = strip_number(contact.phone_number)
        client = self.env['connect.settings'].get_client()
        callerId = self.outgoing_callerid.number or self.caller_id_number or self.env['connect.twilio.outgoing_callerid'].search(
            [('is_default', '=', True)], limit=1).number
        if not callerId:
            return self._hold_contact(
                contact, number, 'The campaign has no caller ID number, and there is no default one.')
        attempt_ref = uuid4().hex
        # Check if it has a test number.
        if self.test_to:
            number = self.test_to
        try:
            twiml = self.with_context(callout_attempt=attempt_ref).render()
            ElementTree.fromstring(str(twiml))
        except PromptMissing as missing:
            return self._hold_contact(contact, number, str(missing))
        except ElementTree.ParseError:
            return self._hold_contact(contact, number, 'A text of the call contains a character that cannot be spoken.')
        gate = self.env['connect.contact.gate']
        try:
            with gate._ai_call_admission(
                    number, partner=contact.partner or None, res_model='connect.callout',
                    res_id=self.id, category=self.contact_category, company=self._ai_company(),
                    origin_key='connect_callout', raising=False) as decision:
                if decision['verdict'] != 'allow':
                    return self._block_contact(contact, number, decision)
                contact._reserve(attempt_ref)
                return self._twilio_place_call(
                    client, contact, attempt_ref,
                    timeout=self.dial_timeout,
                    twiml=twiml,
                    to=number,
                    from_=callerId,
                    status_callback=self._twilio_callback_url('calloutstatus', attempt_ref),
                    # record=record, recording_channels='dual',
                    status_callback_event=['answered', 'completed'],
                    status_callback_method='POST'
                )
        except ContactRefused as refused:
            return self._block_contact(contact, number, refused.decision)

    def _twilio_place_call(self, client, contact, attempt_ref, **call_values):
        """Ask Twilio for the call of a reserved contact and save what came of it."""
        number = call_values['to']
        try:
            call = client.calls.create(**call_values)
        except ContactRefused as refused:
            # The gate stopped the request on its way out, so the attempt does not count.
            contact._settle(
                attempt_ref, in_call=False, status='blocked', current_attempt=contact.current_attempt - 1)
            return self._block_contact(contact, number, refused.decision)
        except Exception as error:
            # Not replayed: the reservation is saved, and Twilio may have placed the call.
            reason = (getattr(error, 'msg', '') or str(error))[:255]
            if refuses_every_call(error):
                error_msg = 'Twilio takes no calls from this account: {}'.format(reason)
                contact._settle(
                    attempt_ref, in_call=False, status='queued', error_message=reason, waits_for_run=False,
                    current_attempt=contact.current_attempt - 1,
                    stop_reason=_('The carrier refuses every call: %s', reason))
            elif not_placed(error):
                error_msg = 'Twilio did not place the call to {}: {}'.format(number, reason)
                contact._settle(attempt_ref, in_call=False, status='failed', error_message=reason)
            else:
                error_msg = 'Twilio did not say whether it placed the call to {}: {}'.format(number, reason)
                contact._settle(
                    attempt_ref, in_call=False, error_message=reason,
                    stop_reason=_('The carrier did not say whether it placed a call. '
                                  'Check the contact marked unconfirmed.'))
            logger.error(error_msg)
            self.sudo().create_log_message(error_msg)
            return False
        contact._settle(attempt_ref, call_sid=call.sid, status='queued', error_message=False)
        return True

    def _refresh_lost_calls(self):
        super()._refresh_lost_calls()
        silent = self._in_flight_contacts().filtered(lambda contact: contact.call_sid and contact._is_silent())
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
    def _called_contact(self, params):
        """The contact of the call Twilio reports on.

        A request can come before the call's reference is saved, or for a call
        Twilio never confirmed. It then names the attempt, and settles it.
        """
        Contact = self.env['connect.callout_contact'].sudo()
        if not params.get('CallSid'):
            return Contact
        contact = Contact.search([('call_sid', '=', params['CallSid'])])
        if contact or not params.get('attempt'):
            return contact
        contact = Contact.search([('attempt_ref', '=', params['attempt']), ('call_sid', '=', False)])
        contact.write({'call_sid': params['CallSid'], 'in_call': True, 'status': 'queued', 'error_message': False})
        return contact

    @api.model
    def _take_unmatched_key(self, params):
        """Keep the stop or opt-out of a call no contact stands for, an opt-out by the number called.

        The request names its campaign. Without that, the choice counts for
        every campaign that has called the number.
        """
        number, digits = normalize_destination(params.get('To')), params.get('Digits')
        if not digits:
            return
        named = str(params.get('campaign') or '')
        campaign = self.sudo().browse(int(named) if named.isdecimal() else []).exists()
        if campaign._take_stop(digits):
            campaign.create_log_message('Number {} made a stop choice'.format(number or params.get('To')))
        if not number:
            if campaign._is_opt_out(digits):
                raise OptOutNotSaved('An opt-out names no number that can be put on the do-not-call list.')
            return
        contacts = self.env['connect.callout_contact'].sudo().search(
            [('callout', '=', campaign.id)] if campaign else [('current_attempt', '>', 0)]
        ).filtered(lambda contact: normalize_destination(contact.phone_number) == number)
        for contact in contacts:
            self._take_opt_out(contact, params)
        if campaign and not contacts and campaign._is_opt_out(digits):
            campaign._list_called_number(number)

    def _is_opt_out(self, digits):
        return bool(digits) and digits in self.choices.filtered('opt_out').mapped('choice_digits')

    def _take_stop(self, digits):
        """Finish the campaign when DIGITS is a stop choice. Returns whether it is."""
        stops = bool(digits) and digits in self.choices.filtered('stop').mapped('choice_digits')
        if stops:
            self.status = 'done'
        return stops

    @api.model
    def _take_opt_out(self, contact, params):
        """Put CONTACT on the do-not-call list when the key pressed is an opt-out choice of its campaign."""
        callout = contact.callout
        if not callout._is_opt_out(params.get('Digits')):
            return
        called = normalize_destination(params.get('To') or callout.test_to or contact.phone_number)
        if called != normalize_destination(contact.phone_number):
            # A test number took the call, not the contact.
            callout._list_called_number(called)
            return
        recorded = contact._record_opt_out()
        contact.skip = True
        callout.sudo().create_log_message(
            'Contact number {} opted out and {}'.format(
                contact.phone_number,
                'is on the do-not-call list' if recorded
                else 'could not be put on the do-not-call list yet; it is retried each time the campaign dials'))

    def _list_called_number(self, number):
        """Put a number no contact keeps on the do-not-call list, or raise OptOutNotSaved."""
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                self.env['connect.contact.revocation'].sudo()._record_do_not_call(
                    self._ai_company(), number, 'connect_callout')
        except Exception as error:
            reraise_if_concurrency_retry(error)
            raise OptOutNotSaved('An opt-out could not be put on the do-not-call list.') from error
        self.sudo().create_log_message('Number {} opted out and is on the do-not-call list'.format(number))

    @api.private
    @api.model
    def on_callout_status(self, params):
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
            # A line is free again.
            if params.get('CallStatus') in ENDED and callout.status == 'running':
                callout._dial_up_to_cap()
            self.env['connect.settings'].connect_reload_view('connect.callout')
            return True
        except Exception as error:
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
            self._take_unmatched_key(params)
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
        if contact.callout._take_stop(params.get('Digits')):
            contact.callout.sudo().create_log_message(
                'Contact number {} made a stop choice'.format(contact.phone_number))
            debug(self, 'Contact choice %s made stop of callout.' % params.get('Digits'))
        # Check if this is an opt-out choice: the number goes on the
        # do-not-call list now.
        self._take_opt_out(contact, params)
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
