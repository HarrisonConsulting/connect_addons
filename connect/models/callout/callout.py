# -*- coding: utf-8 -*-

import logging
import random
import time
import traceback
from datetime import timedelta

from psycopg2.extensions import TRANSACTION_STATUS_INERROR

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, MissingError, UserError
from odoo.service.model import MAX_TRIES_ON_CONCURRENCY_FAILURE
from odoo.addons.connect.tools.concurrency import is_concurrency_error, reraise_if_concurrency_retry
from odoo.addons.connect.tools.contact_contract import CATEGORIES

logger = logging.getLogger(__name__)

# The carrier did not say whether it placed the call; a person decides what comes next.
UNCONFIRMED = 'unconfirmed'
# A call without a report for this long is looked up.
SILENCE = timedelta(minutes=5)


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
    attempt_ref = fields.Char(
        readonly=True, copy=False, index='btree_not_null',
        help="Names the last attempt to call this contact in the carrier's reports of it.")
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

    def _is_silent(self):
        """Whether nothing was heard of the call for so long that it needs looking up."""
        self.ensure_one()
        return self.write_date < fields.Datetime.now() - SILENCE

    def _reserve(self, attempt_ref):
        """Save that the contact is being called, before the carrier is asked.

        Whatever happens from here on, the contact is not due again by itself:
        it stays unconfirmed until the outcome is saved.
        """
        self.ensure_one()
        self.write({
            'attempt_ref': attempt_ref,
            'call_sid': False,
            'in_call': True,
            'status': UNCONFIRMED,
            'error_message': _('The outcome of the call was not saved.'),
            'current_attempt': self.current_attempt + 1,
            'waits_for_run': True,
        })
        self.callout._commit()

    def _settle(self, attempt_ref, stop_reason=None, **values):
        """Save what came of a reserved call, and pause the campaign when STOP_REASON is given.

        A report of the call may have come first; it knows more and is kept.
        Never raises: an outcome that cannot be saved leaves the contact unconfirmed.
        """
        self.ensure_one()

        def save():
            self.env.cr.execute('SELECT id FROM connect_callout_contact WHERE id = %s FOR UPDATE', [self.id])
            self.invalidate_recordset()
            if self.attempt_ref != attempt_ref or self.call_sid or self.status != UNCONFIRMED:
                return
            self.write(values)
            if stop_reason:
                self.callout._pause_run(stop_reason)

        try:
            self.callout._saved(save)
        except Exception as error:
            # Not replayed: the carrier was asked, and the reservation is saved.
            logger.error('Callout %s: the outcome of a call could not be saved (%s)',
                         self.callout.id, type(error).__name__, exc_info=True)

    def action_call_again(self):
        """A person has checked that the unconfirmed call was not placed, so the attempt does not count."""
        contacts = self.filtered(lambda contact: contact.status == UNCONFIRMED)
        if contacts.filtered(lambda contact: not contact._is_silent()):
            raise UserError(_('This contact may still be on that call. Try again in a few minutes.'))
        for contact in contacts:
            contact.write({
                'status': 'queued', 'error_message': False, 'waits_for_run': False, 'in_call': False,
                'current_attempt': max(contact.current_attempt - 1, 0)})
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
    test_to = fields.Char('Test number', help="Override number for testing; all calls route here instead of actual contacts. An opt-out pressed during a test puts this number on the do-not-call list.")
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

    def _commit(self):
        """Save the work so far: what the carrier is asked next cannot be taken back."""
        self.env.cr.commit()

    def _rollback(self):
        self.env.cr.rollback()

    def _saved(self, work, *args):
        """Do WORK and save it, starting it over when another transaction got in its way."""
        for attempt in range(1, MAX_TRIES_ON_CONCURRENCY_FAILURE + 1):
            try:
                if self.env.cr.connection.get_transaction_status() == TRANSACTION_STATUS_INERROR:
                    self._rollback()
                result = work(*args)
                self._commit()
                return result
            except Exception as error:
                self._rollback()
                if attempt == MAX_TRIES_ON_CONCURRENCY_FAILURE or not is_concurrency_error(error):
                    raise
                time.sleep(random.uniform(0.0, 0.1 * 2 ** attempt))

    def _dial_up_to_cap(self):
        """Dial the contacts that are due until every line is taken or nobody is left.

        Called when a person runs the campaign and when a call ends. Every
        contact is a unit of work of its own, saved before the carrier is
        asked, so neither a request that starts over nor a worker that is
        killed makes a person due again. A write conflict is therefore never
        raised from here: it would start the request over for nothing.
        """
        self.ensure_one()
        self._commit()
        tried = set()
        try:
            self._saved(self._prepare_sweep)
            while self._saved(self._dial_next, tried):
                pass
        except Exception as error:
            if is_concurrency_error(error):
                self._leave_to_others()
                return
            self._saved(self._pause_run, _('The campaign could not go on: %s', str(error)[:200]))
            raise

    def _leave_to_others(self):
        """Stop a sweep that other work kept getting in the way of.

        A call that is up starts the next sweep when it ends. Without one
        nothing would, so the campaign pauses.
        """
        def pause():
            self._claim_sweep()
            if not self._in_flight_contacts():
                self._pause_run(_('Other work kept getting in the way of the next call. Run the campaign to go on.'))

        logger.warning('Callout %s: a sweep stops, other work kept getting in its way.', self.id)
        try:
            self._saved(pause)
        except Exception as error:
            if not is_concurrency_error(error):
                raise
            logger.error('Callout %s: a sweep stopped and could not say so.', self.id)

    def _prepare_sweep(self):
        self._claim_sweep()
        self.contacts.filtered('opt_out_pending')._record_opt_out()
        self._refresh_lost_calls()

    def _dial_next(self, tried):
        """Dial one contact. Returns whether to go on.

        TRIED holds the contacts this sweep has been through: one that stays
        due without a call is left for the next sweep.
        """
        self._claim_sweep()
        in_flight = self._in_flight_contacts()
        if self.status != 'running' or len(in_flight) >= self.max_concurrent_calls:
            return False
        contact = self.get_next_contact()
        if not contact:
            if not in_flight:
                self._finish_run()
            return False
        if contact.id in tried:
            return False
        self.originate_call(contact)
        tried.add(contact.id)
        return True

    def _finish_run(self):
        """Nobody is due and no call is up."""
        waiting = self._contacts_with_attempts_left()
        if waiting:
            self.write({
                'status': 'paused',
                'pause_reason': _('Everyone due was called. Contacts with attempts left: %s.', len(waiting))})
        else:
            self.status = 'done'

    def _pause_run(self, reason):
        """Stop calling until a person runs the campaign again, and say why."""
        if self.status == 'running':
            self.write({'status': 'paused', 'pause_reason': reason})
            self.sudo().create_log_message('Campaign paused. {}'.format(reason))

    def _refresh_lost_calls(self):
        """Free the lines of calls that ended without a report. A carrier adds its own check.

        A call without the carrier's reference was cut off while it was being
        placed. Its contact stays unconfirmed.
        """
        cut_off = self._in_flight_contacts().filtered(
            lambda contact: not contact.call_sid and contact._is_silent())
        if cut_off:
            cut_off.write({'in_call': False})
            self._pause_run(_('A call was cut off while it was being placed. Check the contacts marked unconfirmed.'))

    def _claim_sweep(self):
        """Let one transaction at a time choose whom to dial.

        A second one waits here. Because the row is written, not only locked,
        the database then refuses it: it starts over and sees the contacts the
        first one reserved.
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
            except Exception as error:
                reraise_if_concurrency_retry(error)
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
            self._pause_run(reason)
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

        The carrier reserves the contact before it asks for the call. Returns
        False when no call is known to be up; the contact then carries the reason.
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
