# -*- coding: utf-8 -*-

import logging
import traceback
from odoo import _, api, fields, models
from odoo.exceptions import MissingError, AccessError
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry
from odoo.addons.connect.tools.contact_contract import CATEGORIES

logger = logging.getLogger(__name__)

# The carrier did not say whether it placed the call; a person decides what comes next.
UNCONFIRMED = 'unconfirmed'


class CalloutLog(models.Model):
    _name = 'connect.callout_log'
    _description = 'Callout Log'
    _order = 'id desc'

    callout = fields.Many2one('connect.callout', required=True, ondelete='cascade',
                              help="Callout campaign this log entry belongs to.")
    message = fields.Text(required=True, help="Log message text.")


class PromptMissing(Exception):
    """Something the contact is owed on this call cannot be played, so the call is not placed."""


class CallOutChoice(models.Model):
    _name = 'connect.callout_choice'
    _description = 'Callout Choice'

    callout = fields.Many2one('connect.callout', required=True, ondelete='cascade',
                              help="Callout campaign this choice belongs to.")
    choice_digits = fields.Char(required=True, help="DTMF digits or speech input that triggers this choice.")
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
    call_sid = fields.Char(readonly=True, help="The carrier's reference for this call leg.")
    in_call = fields.Boolean(
        readonly=True, copy=False,
        help="The carrier has a call to this contact that has not ended. The contact holds a line "
             "of the campaign and is not dialed again until it ends.")
    choice_digits = fields.Char(readonly=True, help="The touch-tone DTMF keypresses entered by the recipient during the interactive session.")
    call_duration = fields.Integer(readonly=True, help="The billable conversation length in seconds, measured from answer to hangup.")
    dial_attempts = fields.Integer(required=True, default=1, help="The retry threshold defining how many times the dialer will attempt to reach this contact if busy or unanswered.")
    current_attempt = fields.Integer(required=True, default=0, help="The cumulative number of dial operations initiated against this contact during this campaign run.")
    waits_for_run = fields.Boolean(
        readonly=True, copy=False,
        help="The contact was called since Run was last selected. A further attempt waits until "
             "a person selects Run again.")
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

    def _attempted(self, **values):
        """Count one attempt to call the contact, with what came of it."""
        self.ensure_one()
        self.write({'current_attempt': self.current_attempt + 1, 'waits_for_run': True, **values})

    def action_call_again(self):
        """A person has checked that the unconfirmed call may be placed again."""
        contacts = self.filtered(lambda contact: contact.status == UNCONFIRMED)
        contacts.write({'status': 'queued', 'error_message': False, 'waits_for_run': False})
        # Run is offered on a paused campaign, not on a finished one.
        contacts.callout.filtered(lambda callout: callout.status == 'done').write({
            'status': 'paused', 'pause_reason': _('A contact was released to be called again.')})

    def _record_opt_out(self):
        """Put each contact's number on its callout company's do-not-call list.

        A contact whose entry cannot be recorded keeps ``opt_out_pending`` and
        a note on its partner, so the opt-out is retried and never lost.
        Returns True when every entry was recorded.
        """
        Revocation = self.env['connect.contact.revocation'].sudo()
        recorded = True
        for contact in self:
            # What is pending is not part of the entry; a conflict on it is the caller's.
            self.env.flush_all()
            try:
                with self.env.cr.savepoint():
                    Revocation._record_do_not_call(
                        contact.callout._ai_company(), contact.phone_number, 'connect_callout')
            except Exception as error:
                reraise_if_concurrency_retry(error)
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
    _description = 'Callout'

    name = fields.Char(required=True, help="An administrative label used to identify this outbound auto-dialer campaign.")
    dial_timeout = fields.Integer(required=True, default=30, help="The temporal limit in seconds to wait for a ringing phone before aborting and moving to the next attempt.")
    tool_id = fields.Many2one(
        'connect.tool', string='Carrier', ondelete='restrict',
        default=lambda self: self._default_tool_id(),
        help="The carrier connection that places this campaign's calls. A new campaign starts on the first carrier connection that can place them.")
    caller_id_number = fields.Char(
        'Caller ID',
        help="The number shown to each contact. Empty uses the carrier's default outgoing number.")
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
    pause_reason = fields.Char(
        readonly=True, copy=False,
        help="Why the campaign paused by itself. Empty when a person paused it.")
    unconfirmed_count = fields.Integer(
        compute='_compute_unconfirmed_count',
        help="Contacts whose call the carrier neither confirmed nor refused. They are not called "
             "again until a person decides.")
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

    @api.depends('contacts.status')
    def _compute_unconfirmed_count(self):
        for callout in self:
            callout.unconfirmed_count = len(callout.contacts.filtered(lambda c: c.status == UNCONFIRMED))

    def _ai_company(self):
        """The company the contact gate decides this callout's calls for."""
        self.ensure_one()
        return self.company_id or self.env.company

    def _in_flight_contacts(self):
        """Contacts whose call has not ended, whatever it has come to so far."""
        self.ensure_one()
        return self.env['connect.callout_contact'].sudo().search([
            ('callout', '=', self.id),
            ('in_call', '=', True),
        ])

    def _contacts_with_attempts_left(self):
        """Contacts that may still be called, those with the fewest attempts first."""
        self.ensure_one()
        return self.env['connect.callout_contact'].sudo().search([
            ('callout', '=', self.id),
            ('in_call', '=', False),
            ('status', 'not in', ('completed', 'blocked', UNCONFIRMED)),
            ('skip', '=', False),
        ]).filtered(lambda contact: contact.current_attempt < contact.dial_attempts).sorted('current_attempt')

    def _due_contacts(self):
        """Contacts to call now. The rule for when a further attempt is due lives here."""
        return self._contacts_with_attempts_left().filtered(lambda contact: not contact.waits_for_run)

    def get_next_contact(self):
        self.ensure_one()
        contacts = self._due_contacts()
        if len(contacts) > 0:
            return contacts[0]
        else:
            # Return empty set
            self.sudo().create_log_message('No more contacts to dial.')
            return self.env['connect.callout_contact']

    def _dial_up_to_cap(self):
        """Dial new contacts until we hit max_concurrent_calls or run out.

        Called from run() and from on_callout_status when a slot frees up. A
        carrier-rejected dial is skipped so a bad number doesn't stall the
        campaign; `seen` prevents revisiting the same failing contact in the
        same sweep (its attempt has been bumped and it'll be retried on the
        next status webhook).

        An error raised here means that this sweep placed no call, so the
        caller may start over. After a call was placed the sweep ends instead:
        starting over would forget the call and dial the person again.
        """
        self.ensure_one()
        self._claim_sweep()
        self.contacts.filtered('opt_out_pending')._record_opt_out()
        self._refresh_lost_calls()
        slots = max(self.max_concurrent_calls - len(self._in_flight_contacts()), 0)
        dialed = 0
        seen = set()
        while dialed < slots:
            contact = self.get_next_contact()
            if not contact:
                if not self._in_flight_contacts():
                    self._finish_run()
                return dialed
            if contact.id in seen:
                # We've cycled back to a contact we already tried this sweep.
                # Bail out — next status webhook will dial the next slot.
                return dialed
            seen.add(contact.id)
            try:
                with self.env.cr.savepoint():
                    # Refused when someone changed the contact meanwhile. Held, it
                    # keeps the carrier's reference of the call from being refused.
                    self.env.cr.execute(
                        'SELECT id FROM connect_callout_contact WHERE id = %s FOR UPDATE', [contact.id])
                    result = self.originate_call(contact)
            except Exception as error:
                # Not replayed once a call was placed.
                if not dialed:
                    raise
                logger.error('Callout %s: the sweep stops after %s calls (%s)',
                             self.id, dialed, type(error).__name__, exc_info=True)
                return dialed
            if result is not False:
                dialed += 1
        return dialed

    def _finish_run(self):
        """Nobody is due and no call is up."""
        waiting = self._contacts_with_attempts_left()
        if waiting:
            self.write({
                'status': 'paused',
                'pause_reason': _('Everyone due was called. Contacts with attempts left: %s.', len(waiting))})
        else:
            self.status = 'done'

    def _refresh_lost_calls(self):
        """Free the lines of calls that ended without a report. A carrier adds its own check."""

    def _claim_sweep(self):
        """Let one transaction at a time choose whom to dial.

        A second one waits here. Because the row is written, not only locked,
        the database then refuses it: it starts over and sees the calls the
        first one placed.
        """
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE connect_callout SET write_date = now() at time zone 'utc' WHERE id = %s", [self.id])
        self.invalidate_recordset(['write_date'])

    def run(self):
        self.ensure_one()
        self.write({'status': 'running', 'pause_reason': False})
        # A call that is up keeps its last change, which tells how long it has been silent.
        self.contacts.filtered(lambda c: c.waits_for_run and not c.in_call).write({'waits_for_run': False})
        self._dial_up_to_cap()

    def pause(self):
        self.ensure_one()
        self.write({'status': 'paused', 'pause_reason': False})

    def reset(self):
        self.ensure_one()
        self.status = 'draft'
        self.contacts.write({
            'current_attempt': 0,
            'waits_for_run': False,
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

    def _block_contact(self, contact, number, decision):
        """Mark a contact the contact gate refused. It is not dialed again in this run."""
        contact.write({
            'status': 'blocked',
            'error_message': (decision.get('code') or 'refused')[:255],
        })
        self.sudo().create_log_message(
            'Number {} not called: {}'.format(number, decision.get('user_message') or decision.get('code')))
        return False

    def _hold_contact(self, contact, number, reason):
        """Leave a contact due whose call cannot say what it owes the person.

        The next sweep tries again. With no call in flight nothing starts one,
        so the campaign pauses until someone runs it.
        """
        contact.error_message = reason[:255]
        self.sudo().create_log_message(
            'Number {} not called: {} The contact stays due.'.format(number, reason))
        if not self._in_flight_contacts():
            self.write({'status': 'paused', 'pause_reason': reason})
            self.sudo().create_log_message('Campaign paused. Run it again. If it pauses again, check its audio.')
        return False

    @api.model
    def _default_tool_id(self):
        providers = self.env['connect.carrier'].carrier_providers()
        return self.env['connect.tool'].search(
            [('adapter', 'in', providers)], order='id', limit=1)

    def _carrier_provider(self):
        """The carrier of this campaign: its tool's adapter, or the only
        carrier installed when it names none."""
        self.ensure_one()
        if self.tool_id.adapter:
            return self.tool_id.adapter
        providers = self.env['connect.carrier'].carrier_providers()
        return providers[0] if len(providers) == 1 else False

    def originate_call(self, contact):
        """Place the call to `contact` through the campaign's carrier.

        Returns False when the call was not placed; the contact then carries
        the reason.
        """
        self.ensure_one()
        return self.env['connect.carrier']._carrier_call(
            'campaign_originate', self._carrier_provider(), self, contact)

    def _ensure_prompts_cached(self):
        """Render the campaign's recorded prompts ahead of the call; an audio library overrides."""
        return True

    def get_prompt_message(self, gather):
        """Play the campaign message into `gather`; an audio library overrides."""

    def get_closing_message(self, response):
        """Play the closing message before the call ends; an audio library overrides."""

    def _has_closing_prompt(self):
        """Whether the campaign has something to play before the call ends."""
        return False
