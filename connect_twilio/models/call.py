# -*- coding: utf-8 -*-
import logging
import re
import time

from psycopg2 import errors as pg_errors

from odoo import api, fields, models

from twilio.twiml.voice_response import Dial, VoiceResponse

from odoo.addons.connect.models.settings import debug

logger = logging.getLogger(__name__)

IGNORE_ERROR_CODES = ['32009']


class Call(models.Model):
    _inherit = 'connect.call'

    @api.private
    @api.model
    def on_call_action(self, params):
        debug(self, 'Received Twilio call action')
        rejoin = self._conference_rejoin_twiml(params)
        if rejoin:
            return rejoin
        response = VoiceResponse()
        response.hangup()
        return response.to_xml()

    # Conference call control (hold / attended transfer / add participant).
    # Column names match the pre-NG connect.call fields so a database that
    # still has them reuses the columns, and connect_stripe's /resume route
    # can find the room again.
    conference_name = fields.Char(
        string='Conference Name', readonly=True, copy=False,
        help='Twilio conference friendly name once the call is promoted.')
    conference_sid = fields.Char(
        string='Conference SID', readonly=True, copy=False,
        help='Twilio Conference SID, resolved lazily from the name.')
    is_on_hold = fields.Boolean(
        string='On Hold', default=False, copy=False,
        help='Whether the remote party is currently on hold.')
    conference_pending = fields.Boolean(
        string='Conference Pending', default=False, copy=False,
        help='Set while the child leg has been moved into the conference '
             'and the parent leg has not rejoined it yet through its <Dial> '
             'action.')

    def _widget_tool_claim(self):
        """A row with a call_sid was on Twilio: the reader's first Twilio row."""
        self.ensure_one()
        if not self.call_sid:
            return super()._widget_tool_claim()
        connect_user = self.env.user.connect_user
        if not connect_user:
            return self.env['connect.tool']
        return connect_user.ordered_tools('voice').filtered(
            lambda row: row.tool_id.adapter == 'twilio')[:1].tool_id

    def _widget_gone_line_key(self):
        """A row with a call_sid was on Twilio, whoever is reading it now."""
        self.ensure_one()
        return 'twilio' if self.call_sid else super()._widget_gone_line_key()

    def _conference_state_commit(self, vals):
        """Write `vals` on this call in its own, committed transaction.

        The <Dial> action webhook that makes the parent leg rejoin arrives in
        another request while the softphone RPC is still open, so a write in
        the RPC's own transaction would be invisible to it. The RPC therefore
        never writes the call row itself: every conference-state change goes
        through here, which also keeps the two transactions from tripping
        over the same row.
        """
        self.ensure_one()
        for attempt in range(3):
            try:
                with self.env.registry.cursor() as cr:
                    self.with_env(self.env(cr=cr, su=True)).with_context(
                        tracking_disable=True).write(vals)
                return
            except pg_errors.SerializationFailure:
                if attempt == 2:
                    raise
                time.sleep(0.1 * (attempt + 1))

    @api.model
    def _conference_join_twiml(self, conference_name, agent):
        """`<Dial><Conference>` for one leg of a promoted call.

        The agent leaving ends the room; the customer leaving does not, so a
        held or transferred customer keeps the conference alive.
        """
        response = VoiceResponse()
        dial = Dial()
        dial.conference(
            conference_name,
            startConferenceOnEnter=True,
            endConferenceOnExit=bool(agent),
            beep=False,
        )
        response.append(dial)
        return response.to_xml()

    @api.model
    def _conference_rejoin_twiml(self, request):
        """TwiML that puts a parent leg into its pending conference, or None.

        Promotion redirects only the child leg. That completes the parent's
        <Dial>, and Twilio asks the <Dial action> what to do next: while the
        call carries `conference_pending`, the answer is to join the same
        room. Every parent-<Dial> action handler calls this first and keeps
        its own behaviour when it returns None.
        """
        request = request or {}
        if request.get('CallStatus') != 'in-progress':
            return None
        Channel = self.env['connect.channel'].sudo()
        channel = Channel.search(
            [('sid', '=', request.get('CallSid'))], order='id desc', limit=1)
        call = channel.call
        if not call and request.get('DialCallSid'):
            call = Channel.search(
                [('sid', '=', request.get('DialCallSid'))],
                order='id desc', limit=1).call
        call = call.sudo()
        if not call or not call.conference_pending or not call.conference_name:
            return None
        # The parent is the agent on an outbound call (their softphone dialled
        # out) and the customer on an inbound one.
        agent = bool(channel.caller_pbx_user) if channel else (
            call.direction == 'outgoing')
        call.with_context(tracking_disable=True).write(
            {'conference_pending': False})
        logger.info(
            'Parent leg %s rejoins conference %s of call %s',
            request.get('CallSid'), call.conference_name, call.id)
        return self._conference_join_twiml(call.conference_name, agent)

    @api.private
    @api.model
    def on_call_status(self, params):
        """Twilio webhook adapter: map params, delegate to core, handle Twilio-specific logic."""
        channel = self.env['connect.channel'].on_call_status(params)
        self = self.sudo()
        if not channel:
            return False
        # A child callback can precede its parent. Do not register a
        # second call or post a premature CRM note for this leg.
        if channel.parent_sid and not channel.parent_channel and not channel.call:
            return False

        # Extract Twilio-specific error data
        error_data = None
        if (params.get('ErrorCode')
                and params.get('ErrorCode') not in IGNORE_ERROR_CODES):
            error_data = {
                'error_code': params.get('ErrorCode'),
                'error_message': params.get('ErrorMessage'),
            }

        # Core call processing
        call_id = self.process_call_event(channel, error_data)
        if channel.call and not channel.parent_sid:
            channel._twilio_link_waiting_children()

        # An AI call is decided again when it is answered: consent withdrawn
        # or a do-not-call entry made while it rang ends it before the agent.
        if (params.get('CallStatus') == 'in-progress'
                and channel.call
                and channel.call.direction == 'outgoing'
                and channel.call.ai_consent_id):
            call = channel.call
            self._ai_answer_recheck(
                params.get('CallSid'), call.called, partner=call.partner,
                res_model='connect.call', res_id=call.id, category=call.ai_call_category or None,
                origin_key='connect_twilio')

        # Twilio-specific: Desktop notification for incoming SIP calls
        if (channel.call
                and channel.call.direction == 'incoming'
                and params.get('CallStatus') == 'initiated'
                and (params.get('To') or '').startswith('sip:')):
            channel.connect_notify()

        # Twilio-specific: Error notification to caller
        if error_data and channel.call:
            user = channel.caller_user or channel.call.caller_user
            if channel.call.direction == 'outgoing' and user:
                if 'No International Permission' in params.get(
                    'ErrorMessage', ''
                ):
                    message_text = re.sub(
                        r'(https?://\S+)',
                        r'<strong><a target="_blank" href="\1">'
                        r'your Twilio Console</a></strong>',
                        params.get('ErrorMessage', ''),
                    )
                else:
                    message_text = params.get('ErrorMessage', '')
                self.env['connect.settings'].connect_notify(
                    notify_uid=user.id,
                    title="Call Error",
                    message=message_text,
                    warning=True,
                )

        return call_id

    @api.private
    @api.model
    def _ai_answer_recheck(self, call_sid, to, partner=None, res_model=None, res_id=None,
                           category=None, company=None, origin_key='ai_voice'):
        """Decide an answered AI call again and hang it up when it is refused now.

        Returns the decision. A hang-up that fails is logged; the refusal
        stays recorded either way.
        """
        decision = self.env['connect.contact.gate']._admit_ai_call(
            to, partner=partner or None, res_model=res_model, res_id=res_id,
            category=category, company=company, origin_key=origin_key,
            moment='answer', raising=False)
        if decision['verdict'] != 'allow' and call_sid:
            try:
                client = self.env['connect.settings'].sudo().get_client()
                client.calls(call_sid).update(status='completed')
            except Exception:
                # Not replayed: this only asks the carrier to hang up.
                logger.error('AI call %s was refused at answer and could not be hung up.',
                             call_sid, exc_info=True)
        return decision

    @api.private
    @api.model
    def on_vm_recording_status(self, params):
        return self.env['connect.recording']._twilio_completion(params, voicemail=True)
