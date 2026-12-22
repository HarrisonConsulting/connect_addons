# -*- coding: utf-8 -*-

import json
import logging
import traceback
from urllib.parse import urljoin
from odoo import _, fields, models, api, release
from odoo.exceptions import MissingError, AccessError
from odoo.addons.connect_pbx.models.audio_referrer_mixin import (
    SELECTABLE_AUDIO_STATES,
)
from odoo.addons.connect.models.settings import strip_number, debug
from odoo.addons.connect.tools.contact_contract import CATEGORIES, ContactRefused
from twilio.base.exceptions import TwilioRestException
from twilio.twiml.voice_response import Gather, VoiceResponse, Say, Hangup

logger = logging.getLogger(__name__)


class CalloutLog(models.Model):
    _name = 'connect.callout_log'
    _description = 'Callout Log'
    _order = 'id desc'

    callout = fields.Many2one('connect.callout', required=True, ondelete='cascade',
                              help="Callout campaign this log entry belongs to.")
    message = fields.Text(required=True, help="Log message text.")


class AudioReferrersRegistration(models.Model):
    _inherit = 'connect.audio'

    def _audio_referrers(self):
        refs = super()._audio_referrers()
        # Running/paused campaigns actively dial contacts through these
        # prompts. Draft/cancelled/done campaigns don't route live calls —
        # the audio exists on the record but isn't reached.
        def _active(rec):
            if rec.status == 'running':
                return True
            return f'callout {rec.status}'
        refs.extend([
            ('connect.callout', 'message_audio_id', _active),
            ('connect.callout', 'closing_audio_id', _active),
        ])
        return refs

    @api.model
    def _reachability_entry_points(self):
        """Running callout campaigns are outbound entry points — same role
        as inbound DIDs for the may-reach BFS."""
        entries = list(super()._reachability_entry_points())
        entries.append(('connect.callout', [('status', '=', 'running')]))
        return entries

    @api.model
    def _reachability_successors(self, record):
        succ = list(super()._reachability_successors(record))
        if record._name == 'connect.callout':
            if record.message_audio_id:
                succ.append(('connect.audio', record.message_audio_id.id))
            if record.closing_audio_id:
                succ.append(('connect.audio', record.closing_audio_id.id))
        return succ


class CallOutChoice(models.Model):
    _name = 'connect.callout_choice'
    _description = 'Callout Choice'

    callout = fields.Many2one('connect.callout', required=True, ondelete='cascade',
                              help="Callout campaign this choice belongs to.")
    choice_digits = fields.Char(required=True, help="DTMF digits or speech input that triggers this choice.")
    twiml = fields.Many2one('connect.twilio.twiml', help="TwiML script to execute when this choice is selected.")
    stop = fields.Boolean(help="If checked, selecting this choice stops the entire callout campaign.")
    skip = fields.Boolean(help="If checked, selecting this choice skips the current contact.")
    opt_out = fields.Boolean(
        string='Opt out',
        help="If checked, selecting this choice puts the number on the do-not-call list at once, "
             "so no AI or automated call reaches it again.")
    speech = fields.Char(help="Speech recognition phrase for this choice.")


class CalloutContact(models.Model):
    _name = 'connect.callout_contact'
    _description = 'Callout Contact'
    _order = 'id'

    callout = fields.Many2one('connect.callout', required=True, ondelete='cascade',
                              help="The parent callout campaign managing this contact's outbound call lifecycle.")
    partner = fields.Many2one('res.partner', ondelete='set null',
                              help="The associated partner directory entry used to retrieve contact details and track interaction history.")
    phone_number = fields.Char(required=True, help="The E.164-formatted target telephone number for outbound dialing.")
    status = fields.Char(default='queued', required=True, help="The real-time status tracking of the dial progress (e.g., queued, ringing, completed, failed, or blocked when the contact gate refused the call).")
    call_sid = fields.Char(readonly=True, help="The unique API transaction identifier assigned by Twilio to trace this specific call leg.")
    choice_digits = fields.Char(readonly=True, help="The touch-tone DTMF keypresses entered by the recipient during the interactive session.")
    call_duration = fields.Integer(readonly=True, help="The billable conversation length in seconds, measured from answer to hangup.")
    dial_attempts = fields.Integer(required=True, default=1, help="The retry threshold defining how many times the dialer will attempt to reach this contact if busy or unanswered.")
    current_attempt = fields.Integer(required=True, default=0, help="The cumulative number of dial operations initiated against this contact during this campaign run.")
    skip = fields.Boolean(help="If checked, this contact will be skipped in the campaign.")
    validate_answer = fields.Boolean(help="Enforces that the call is only marked successful if the recipient interacts (prevents voicemail false-positives).")
    error_message = fields.Char('Error', readonly=True, help="Error message from the last failed call attempt.")
    ref_model = fields.Char(help="Technical model name for the source record reference.")
    ref_res_id = fields.Integer(help="Database ID of the source record reference.")
    done_status = fields.Boolean(compute='_get_done_status', help="Whether this contact's call has reached a final status.")
    opt_out_pending = fields.Boolean(
        readonly=True,
        help="The contact opted out and the do-not-call entry could not be recorded yet. "
             "It is tried again each time the campaign dials.")

    def _get_done_status(self):
        DONE_STATUSES = [
            'completed', 'busy', 'no-answer', 'canceled', 'failed', 'blocked'
        ]
        for rec in self:
            rec.done_status = rec.status in DONE_STATUSES

    def _record_opt_out(self):
        """Put each contact's number on its callout company's do-not-call list.

        A contact whose entry cannot be recorded keeps ``opt_out_pending`` and
        a note on its partner, so the opt-out is retried and never lost.
        Returns True when every entry was recorded.
        """
        Revocation = self.env['connect.contact.revocation'].sudo()
        recorded = True
        for contact in self:
            try:
                with self.env.cr.savepoint():
                    Revocation._record_do_not_call(
                        contact.callout._ai_company(), contact.phone_number, 'connect_callout')
            except Exception:
                logger.error('Opt-out from %s could not be put on the do-not-call list; it will be retried.',
                             contact.phone_number, exc_info=True)
                recorded = False
                if not contact.opt_out_pending:
                    contact.opt_out_pending = True
                    if contact.partner:
                        contact.partner.sudo().message_post(
                            body=_('Opted out of AI calls from callout %(callout)s on %(number)s. '
                                   'The do-not-call entry could not be recorded yet and is retried '
                                   'each time the campaign dials.',
                                   callout=contact.callout.name, number=contact.phone_number),
                            message_type='comment', subtype_xmlid='mail.mt_note')
                continue
            contact.opt_out_pending = False
        return recorded


class CallOut(models.Model):
    _name = 'connect.callout'
    _inherit = ['connect.tts.mixin', 'connect.audio.referrer.mixin']
    _description = 'Callout'

    _audio_reference_fields = (
        'message_audio_id', 'closing_audio_id',
    )
    _audio_reference_trigger_fields = ('status',)
    # Running campaigns are reachability entry points. Status flips and
    # audio-field changes both shift the graph.
    _audio_reachability_fields = (
        'status',
        'message_audio_id', 'closing_audio_id',
    )

    name = fields.Char(required=True, help="An administrative label used to identify this outbound auto-dialer campaign.")
    dial_timeout = fields.Integer(required=True, default=30, help="The temporal limit in seconds to wait for a ringing phone before aborting and moving to the next attempt.")
    log_model = fields.Char(help="Technical model name to post log messages to via chatter.")
    log_res_id = fields.Integer(help="Database ID of the record to post log messages to.")
    logs = fields.One2many('connect.callout_log', 'callout', help="Log entries for this callout campaign.")
    status = fields.Selection(
        selection=[
            ('draft', 'Draft'), ('running', 'Running'), ('paused', 'Paused'),
            ('cancelled', 'Cancelled'), ('done', 'Done')],
        required=True, default='draft',
        help="The current campaign stage (e.g., running, paused, done) governing the active dialing loop.",
    )
    outgoing_callerid = fields.Many2one(
        'connect.twilio.outgoing_callerid',
        ondelete='restrict',
        domain=['|', ('status', '=', 'validated'), ('callerid_type', '=', 'number')],
        help="The validated outgoing telephone number displayed on the recipient's Caller ID.")
    gather_input = fields.Boolean(help="Enables interactive response gathering, transitioning the outbound call into an active IVR menu.")
    gather_input_type = fields.Selection(
        string='Input Type',
        selection=[('dtmf speech', 'DTMF + speech'), ('dtmf', 'DTMF'), ('speech', 'Speech')],
        required=True,
        default='dtmf',
        help="Determines the allowed input modality: touch-tone DTMF, vocal speech recognition, or both.")
    gather_timeout = fields.Integer(default=5, help="The pause interval in seconds to wait for keypresses or speech before triggering the timeout fallback path.")
    gather_hints = fields.Char(
        'Hints', default='This is a phrase I expect to hear, department name or extension number',
        help="Speech recognition hints to improve accuracy.")
    message_audio_id = fields.Many2one('connect.audio', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        string='Message Audio',
        help="The primary audio prompt or announcement played upon connect. Supports dynamic placeholders (e.g., {name}) for personalized TTS.")
    message_preview = fields.Html(
        related='message_audio_id.latest_utterance_id.preview_audio',
        string='Message Preview', sanitize=False)
    closing_audio_id = fields.Many2one('connect.audio', ondelete='set null',
        domain=[('state', 'in', SELECTABLE_AUDIO_STATES)],
        string='Closing Audio',
        help="The final audio recording played immediately before hanging up the call on exit paths.")
    closing_preview = fields.Html(
        related='closing_audio_id.latest_utterance_id.preview_audio',
        string='Closing Preview', sanitize=False)
    gather_digits = fields.Integer(required=True, default=1, help="Number of DTMF digits to collect.")
    choices = fields.One2many('connect.callout_choice', 'callout', help="Available choices for this callout campaign.")
    contacts = fields.One2many('connect.callout_contact', 'callout', help="Contacts to dial in this callout campaign.")
    test_to = fields.Char('Test number', help="Override number for testing; all calls route here instead of actual contacts.")
    max_concurrent_calls = fields.Integer(required=True, default=1,
        help="The maximum concurrency limit of outbound telephone lines to dial simultaneously (higher numbers increase throughput).")
    active = fields.Boolean(default=True, help="Uncheck to archive this callout campaign.")
    company_id = fields.Many2one(
        'res.company', default=lambda self: self.env.company, ondelete='restrict',
        help="The company placing these calls: its consent, do-not-call list, calling hours "
             "and AI disclosure apply.")
    contact_category = fields.Selection(
        [(c, c.replace('_', ' ').capitalize()) for c in CATEGORIES],
        string='Call purpose', required=True, default='marketing',
        help="Marketing calls need marketing consent from each contact; every other purpose "
             "takes informational or marketing consent.")

    def _ai_company(self):
        """The company the contact gate decides this callout's calls for."""
        self.ensure_one()
        return self.company_id or self.env.company

    def _in_flight_contacts(self):
        """Contacts that Twilio is actively handling — dialed but not resolved."""
        self.ensure_one()
        DONE = ('completed', 'busy', 'no-answer', 'canceled', 'failed')
        return self.env['connect.callout_contact'].sudo().search([
            ('callout', '=', self.id),
            ('call_sid', '!=', False),
            ('status', 'not in', DONE),
        ])

    def get_next_contact(self):
        self.ensure_one()
        in_flight_ids = self._in_flight_contacts().ids
        contacts = self.env['connect.callout_contact'].sudo().search([
            ('callout', '=', self.id),
            ('id', 'not in', in_flight_ids),
            ('status', 'not in', ('completed', 'blocked')),
            ('skip', '=', False)
        ])
        # Filter contacts by number of dial attempts
        contacts = contacts.filtered(lambda x: x.current_attempt < x.dial_attempts)
        if len(contacts) > 0:
            return contacts[0]
        else:
            # Return empty set
            self.sudo().create_log_message('No more contacts to dial.')
            return self.env['connect.callout_contact']

    def _dial_up_to_cap(self):
        """Dial new contacts until we hit max_concurrent_calls or run out.

        Called from run() and from on_callout_status when a slot frees up. A
        Twilio-rejected dial is skipped so a bad number doesn't stall the
        campaign; `seen` prevents revisiting the same failing contact in the
        same sweep (its attempt has been bumped and it'll be retried on the
        next status webhook).
        """
        self.ensure_one()
        self.contacts.filtered('opt_out_pending')._record_opt_out()
        slots = max(self.max_concurrent_calls - len(self._in_flight_contacts()), 0)
        dialed = 0
        seen = set()
        while dialed < slots:
            contact = self.get_next_contact()
            if not contact:
                if not self._in_flight_contacts():
                    self.status = 'done'
                return dialed
            if contact.id in seen:
                # We've cycled back to a contact we already tried this sweep.
                # Bail out — next status webhook will dial the next slot.
                return dialed
            seen.add(contact.id)
            result = self.originate_call(contact)
            if result is not False:
                dialed += 1
        return dialed

    def run(self):
        self.ensure_one()
        self.status = 'running'
        self._dial_up_to_cap()

    def pause(self):
        self.ensure_one()
        self.status = 'paused'

    def reset(self):
        self.ensure_one()
        self.status = 'draft'
        self.contacts.write({
            'current_attempt': 0,
            'choice_digits': '',
            'error_message': '',
            'call_duration': 0,
            'skip': False,
            'status': 'queued',
        })
        self.sudo().logs.unlink()

    def cancel(self):
        self.ensure_one()
        self.status = 'cancelled'
        self.contacts.filtered(lambda c: c.status == 'queued').write({
            'status': 'canceled',
        })
        self.sudo().create_log_message('Campaign cancelled')

    def create_log_message(self, message):
        self.ensure_one()
        callout = self
        self.env['connect.callout_log'].create({
            'callout': callout.id,
            'message': message
        })
        # Log to chatter of the target model
        if callout.log_model and callout.log_res_id:
            try:
                record = self.env[callout.log_model].browse(callout.log_res_id)
                record.with_context(tracking_disable=True).message_post(body=message)
            except (ValueError, KeyError) as e:
                logger.warning(
                    'Log to chatter failed for model=%s id=%s (callout=%s): %s',
                    callout.log_model, callout.log_res_id, callout.id, e)
            except MissingError as e:
                logger.warning(
                    'Record not found for chatter log: model=%s id=%s (callout=%s): %s',
                    callout.log_model, callout.log_res_id, callout.id, e)
            except AccessError as e:
                logger.warning(
                    'Access denied for chatter log: model=%s id=%s (callout=%s): %s',
                    callout.log_model, callout.log_res_id, callout.id, e)
            except Exception:
                logger.error(
                    'Unexpected error logging to chatter: model=%s id=%s (callout=%s)\n%s',
                    callout.log_model, callout.log_res_id, callout.id,
                    traceback.format_exc())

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
        """
        self.ensure_one()
        response = VoiceResponse()
        # The AI disclosure is the first thing the callee hears, before any
        # recording notice or campaign message.
        self.env['connect.audio'].play_ai_disclosure(response, self._ai_company())
        # Uniform "recording for quality assurance" notice — the SAME
        # connect.audio the realtime voice-agent origination plays — emitted to
        # the callee before the campaign message/gather. Resolved via the
        # shared config param so the wording stays in one place. Defensive: a
        # render failure is logged and the campaign TwiML proceeds without it.
        notice_audio = self.env['connect.audio'].sudo().resolve_qa_recording_notice()
        if notice_audio:
            try:
                notice_audio.play_on(response)
            except Exception as e:
                logger.warning(
                    'QA recording notice render failed for callout %s '
                    '(campaign proceeds without it): %s', self.id, e)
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
            if self.closing_audio_id:
                self.get_closing_message(response)
            response.hangup()
        return response

    def _ensure_prompts_cached(self):
        """Synchronously render prompt/closing audios so the Twilio
        action webhook fetches a cached utterance URL instead of blocking
        on live synthesis. Failures are logged but not raised — the
        per-audio fallback in get_*_message still emits <Say>.
        """
        self.ensure_one()
        for audio_field in ('message_audio_id', 'closing_audio_id'):
            audio = self[audio_field]
            if not audio:
                continue
            try:
                audio.render(record=self)
            except Exception as e:
                logger.warning(
                    'Pre-cache failed for callout %s %s: %s — fallback to <Say>.',
                    self.id, audio_field, e)

    def originate_call(self, contact):
        self.ensure_one()
        self._ensure_prompts_cached()
        number = strip_number(contact.phone_number)
        client = self.env['connect.settings'].get_client()
        get_param = self.env['connect.settings'].sudo().get_param
        callerId = self.outgoing_callerid.number or self.env['connect.twilio.outgoing_callerid'].search(
            [('is_default', '=', True)], limit=1).number
        if not callerId:
            self.sudo().create_log_message(
                'Callout CallerID number not set / Default CallerID number not set.')
            return False
        api_url = get_param('api_url')
        status_url = urljoin(api_url, 'twilio/webhook/calloutstatus')
        # Check if it has a test number.
        if self.test_to:
            number = self.test_to
        gate = self.env['connect.contact.gate']
        try:
            with gate._ai_call_admission(
                    number, partner=contact.partner or None, res_model='connect.callout',
                    res_id=self.id, category=self.contact_category, company=self._ai_company(),
                    origin_key='connect_callout', raising=False) as decision:
                if decision['verdict'] != 'allow':
                    return self._block_contact(contact, number, decision)
                call = client.calls.create(
                    timeout=self.dial_timeout,
                    twiml=self.render(),
                    to=number,
                    from_=callerId,
                    status_callback=status_url,
                    # record=record, recording_channels='dual',
                    status_callback_event=['answered', 'completed'],
                    status_callback_method='POST'
                )
        except ContactRefused as refused:
            return self._block_contact(contact, number, refused.decision)
        except TwilioRestException as e:
            error_msg = 'Twilio API error for {}: {}'.format(number, e.msg)
            logger.error(error_msg)
            contact.write({
                'status': 'failed',
                'error_message': e.msg[:255] if e.msg else str(e)[:255],
                'current_attempt': contact.current_attempt + 1,
            })
            self.sudo().create_log_message(error_msg)
            return False
        except (ConnectionError, OSError) as e:
            error_msg = 'Network error calling {}: {}'.format(number, e)
            logger.error(error_msg)
            contact.write({
                'status': 'failed',
                'error_message': str(e)[:255],
                'current_attempt': contact.current_attempt + 1,
            })
            self.sudo().create_log_message(error_msg)
            return False
        contact.write({
            'call_sid': call.sid,
            'current_attempt': contact.current_attempt + 1,
        })

    def _block_contact(self, contact, number, decision):
        """Mark a contact the contact gate refused. It is not dialed again in this run."""
        contact.write({
            'status': 'blocked',
            'error_message': (decision.get('code') or 'refused')[:255],
        })
        self.sudo().create_log_message(
            'Number {} not called: {}'.format(number, decision.get('user_message') or decision.get('code')))
        return False

    @api.model
    def on_callout_status(self, params):
        try:
            debug(self, 'On callout status: %s' % json.dumps(params, indent=2))
            contact = self.env['connect.callout_contact'].sudo().search([('call_sid', '=', params.get('CallSid'))])
            if not contact:
                logger.error('Cannot find contact by call sid: %s', params.get('CallSid'))
                return False
            callout = contact.callout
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
            if contact.status in ('not-validated', 'blocked'):
                data['status'] = contact.status
            if contact.status == 'blocked':
                data.pop('error_message')
            contact.write(data)
            callout.create_log_message(
                'Number: {} CallStatus: {}'.format(
                    contact.phone_number, params.get('CallStatus'))
            )
            # Check if we have more contacts to dial. A slot just freed up —
            # refill up to max_concurrent_calls. When this is the last in-flight
            # call and no queued contacts remain, _dial_up_to_cap marks the
            # campaign done.
            if params.get('CallStatus') in ['busy', 'completed', 'no-answer']:
                if callout.status == 'running':
                    callout._dial_up_to_cap()
            self.env['connect.settings'].connect_reload_view('connect.callout')
            return True
        except Exception:
            logger.error(
                'on_callout_status failed for CallSid=%s\n%s',
                params.get('CallSid'), traceback.format_exc())
            return False

    @api.model
    def on_callout_action(self, params):
        debug(self, 'On callout action: %s' % json.dumps(params, indent=2))
        contact = self.env['connect.callout_contact'].sudo().search([('call_sid', '=', params.get('CallSid'))])
        if not contact:
            logger.error('Cannot find contact by call sid: %s', params.get('CallSid'))
            response = VoiceResponse()
            self.tts_system_message(response, 'error.no_contact')
            response.hangup()
            return response
        response = VoiceResponse()
        if contact.callout.closing_audio_id:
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
        optout_choices = contact.callout.choices.filtered('opt_out').mapped('choice_digits')
        if params.get('Digits') and params.get('Digits') in optout_choices:
            recorded = contact._record_opt_out()
            contact.skip = True
            contact.callout.sudo().create_log_message(
                'Contact number {} opted out and {}'.format(
                    contact.phone_number,
                    'is on the do-not-call list' if recorded
                    else 'could not be put on the do-not-call list yet; it is retried each time the campaign dials'))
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
            except Exception as e:
                logger.exception('TwiML choice error:')
                response = VoiceResponse()
                self.tts_system_message(response, 'error.choice_error')
                return response
        # Check if there was no choice but validate answer is set.
        if not params.get('Digits') and contact.validate_answer:
            # Reset contact status to not validated.
            contact.status = 'not-validated'
        elif params.get('Digits') and contact.status == 'not-validated':
            # Reset last call status.
            contact.status = 'received-input'
        return response

    def get_prompt_message(self, gather):
        """Play message_audio_id into the gather. Silent no-op when unset —
        upstream render() always invokes this under gather_input so a
        campaign without a prompt audio lands in a silent Gather by design.
        """
        debug(self, 'Saying prompt message for CallOut {}'.format(self.name))
        if not self.message_audio_id:
            return
        try:
            self.message_audio_id.play_on(gather, record=self)
        except Exception as e:
            logger.error('Audio render failed for callout %s prompt: %s', self.id, e)

    def get_closing_message(self, response):
        """Play closing_audio_id before hangup. No-op when unset."""
        debug(self, 'Saying closing message for CallOut {}'.format(self.name))
        if not self.closing_audio_id:
            return
        try:
            self.closing_audio_id.play_on(response, record=self)
        except Exception as e:
            logger.error('Audio render failed for callout %s closing: %s', self.id, e)
