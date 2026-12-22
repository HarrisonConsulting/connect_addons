"""Add a person to a plan: who, the caller ID, their SIP phone, and their line.

Their SIP phone is typed as its address. The seat is approved when the person is added, and any
other seat of theirs on the plan is switched off. Nothing is approved before that. _assign_line
never lets the new line take over from what the person uses today. Every sentence a person reads
comes from tools/words.py.
"""
import hashlib
import json
import re

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import hmac, html_escape

from ..tools import words
from ..tools.policy import SIP_ADDRESS
from ..tools.privacy import last4, sip_shown
from .onboarding import approve_seat, check_seat_count, clean_sip_address, deck_actor, seat_endpoint, seats_of


STEPS = [('1', '1 · Who'), ('2', '2 · Caller ID'), ('3', '3 · Their SIP phone'), ('4', '4 · Confirm')]
SELECTION = frozenset({'config_id', 'user_id'})
INPUTS = SELECTION | {'sip_address', 'caller_number_id'}
STARTED_OVER = 'Something changed while this was open, so setup went back to the start. Nothing was saved.'
WOULD_TAKE_OVER = ('Adding this line would change which service this person calls or texts with today, '
                   'so nothing was changed. Put their services in order on their Connect user first.')
NO_SERVICE = ('This person uses %s today, but Connect has no single service for it that they can use, '
              'so nothing was changed. Give them that service on their Connect user first.')
OTHER_ROLE = ('This person already has this plan as a backup or for texts only, so nothing was changed. '
              'Change that on their Connect user first.')


class ApidazePersonOnboarding(models.TransientModel):
    _name = 'connect.apidaze.person.onboarding'
    _inherit = ['connect.apidaze.provider']
    _description = 'Add a person to a calling plan'

    config_id = fields.Many2one(
        'connect.apidaze.config', string='Plan', ondelete='cascade',
        default=lambda self: self.env['connect.apidaze.config'].search(
            [('company_id', '=', self.env.company.id)], order='id', limit=1),
        help='The plan this person will call on.')
    user_id = fields.Many2one(
        'res.users', string='Person', ondelete='cascade',
        help='The person who will call on this plan.')
    caller_number_id = fields.Many2one(
        'connect.apidaze.number', string='Caller ID', ondelete='cascade',
        help='The number people see when this person calls. It comes from the numbers your provider assigned.')
    sip_address = fields.Char(
        string='SIP phone',
        help='The SIP address their phone service shows for their SIP phone, like name@domain. '
             'Connect rings it first and connects the call when they pick up. '
             'It is cleared when this person is added.')
    endpoint_id = fields.Many2one(
        'connect.apidaze.endpoint', string='Their SIP phone on this plan', readonly=True, ondelete='set null',
        help='The SIP phone this setup is adding. Only the server sets it.')
    step = fields.Selection(STEPS, default='1', required=True, readonly=True,
                            help='Where this setup has got to. Only the server moves it.')
    finished = fields.Boolean(readonly=True, help='Whether this person has been added.')
    step_notes = fields.Json(default=lambda self: {}, readonly=True,
                           help='What each step found. It holds no phone number. It holds the SIP address of the phone added.')
    binding = fields.Char(readonly=True, help='A fingerprint of what the steps were done against.')
    notice = fields.Char(readonly=True, help='Why setup went back to the start, if it did.')
    summary = fields.Text(compute='_compute_summary', string='So far', help='What each step found, in words.')
    try_result = fields.Char(
        compute='_compute_try_result', string='First call',
        help='What the last check for a first call found, in words. It shows the last four digits of a number only.')
    try_how = fields.Char(
        compute='_compute_try_result', string='How to try it',
        help='What to ask the person to do so that a first call reaches Connect.')
    company_id = fields.Many2one(related='config_id.company_id', help='The company of the plan.')
    plan_calling = fields.Boolean(related='config_id.dial_enabled', string='Calling is on for this plan',
                                  help='Calls start only once Set up calling has turned calling on.')

    def _actor(self):
        return deck_actor(self, 'add a person to a calling plan')

    def _authorize(self, steps=None):
        self.ensure_one()
        actor = self._actor()
        real = self.with_user(actor)
        real.check_access('read')
        real.check_access('write')
        if self.create_uid != actor:
            raise AccessError('Use your own setup window.')
        if self.config_id and self.config_id.company_id not in actor.company_ids:
            raise AccessError('That plan belongs to a company not available to you.')
        if steps and self.step not in steps:
            raise UserError('This is not available at this step.')
        return real

    @api.model_create_multi
    def create(self, vals_list):
        self._actor()
        for vals in vals_list:
            if set(vals) - INPUTS:
                raise AccessError('Setup progress is kept by the server.')
        records = super().create([
            dict(vals, step='1', finished=False, step_notes={}, binding=False, notice=False,
                 endpoint_id=False)
            for vals in vals_list])
        for record in records:
            record._authorize()
            record._store({'binding': record._fingerprint()})
        return records

    def write(self, vals):
        if set(vals) - INPUTS:
            raise AccessError('Setup progress is kept by the server.')
        for record in self:
            record._authorize()
            record._fresh()
        result = super().write(vals)
        for record in self:
            record._authorize()
            if set(vals) & SELECTION:
                record._rewind('1')
        return result

    @api.depends('step_notes')
    def _compute_summary(self):
        for record in self:
            record.summary = '\n'.join(
                '%s: %s' % (label, (record.step_notes or {}).get(step, {}).get('note', 'not done yet'))
                for step, label in STEPS)

    @api.depends('step_notes', 'finished', 'config_id', 'endpoint_id', 'caller_number_id')
    def _compute_try_result(self):
        for record in self:
            record.try_result = ((record.step_notes or {}).get('try') or {}).get('result') or False
            record.try_how = False
            if record.finished and record.caller_number_id:
                parts = [words.TRY_HOW % {'number': last4(record.caller_number_id.e164)}]
                seat = record.endpoint_id.sudo()
                if seat.endpoint_type == 'browser' and not seat.ready_at:
                    parts.append(words.NOT_OPENED_YET)  # only a browser seat has a panel to open
                record.try_how = ' '.join(parts)

    def _first_name(self):
        """What to call the person in a sentence: their first name."""
        name = (self.user_id.name or '').split()
        return name[0] if name else 'them'

    def _store(self, vals):
        return super(ApidazePersonOnboarding, self).write(vals)

    def _endpoints(self):
        return seats_of(self.env, self.config_id, self.user_id)

    def _fingerprint(self):
        config, user = self.config_id.sudo(), self.user_id.sudo()
        env = self.env(su=True)

        def keyed(value):
            return hmac(env, 'connect_apidaze.deck', value or '')
        connect_user = self.env['connect.user'].sudo().with_context(active_test=False).search(
            [('user', '=', user.id)], limit=1) if user else self.env['connect.user']
        # A phone is bound as its keyed digest, so no address is kept anywhere.
        data = [config.id, config.company_id.id, user.id, user.active,
                sorted(config._number_rows().filtered('listed').mapped('e164')) if config else [],
                [(row.endpoint_type, keyed(row.identity), row.caller_id, row.approved)
                 for row in self._endpoints().sorted('id')],
                connect_user.originate_provider or '', connect_user.message_provider or '',
                [(row.tool_id.id, row.role, row.use, row.sequence)
                 for row in connect_user.sudo().tool_assignment_ids.sorted('id')]]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def _rewind(self, step):
        step_notes = {key: value for key, value in (self.step_notes or {}).items()
                      if key.isdigit() and int(key) < int(step)}
        self._store({'step': step, 'step_notes': step_notes, 'binding': self._fingerprint(),
                     'finished': False, 'notice': False})
        if int(step) <= 2:
            self._store({'endpoint_id': False})

    def _fresh(self):
        if self.binding and self.binding != self._fingerprint():
            self._rewind('1')
            self._store({'notice': STARTED_OVER})
            return False
        return True

    def _record(self, step, note):
        step_notes = dict(self.step_notes or {})
        step_notes[step] = {'note': note, 'time': fields.Datetime.to_string(fields.Datetime.now())}
        self._store({'step_notes': step_notes, 'binding': self._fingerprint(), 'notice': False})

    def _open(self):
        return {'type': 'ir.actions.act_window', 'name': 'Add a person', 'res_model': self._name,
                'res_id': self.id, 'view_mode': 'form', 'views': [(False, 'form')], 'target': 'new',
                'context': {'allowed_company_ids': self.env.companies.ids}}

    # What each step checks. Finishing runs all of them again.
    def _check_person(self):
        config, user = self.config_id, self.user_id
        if not config or not user:
            raise UserError('Choose a plan and a person.')
        if not user.active or user.share:
            raise UserError('That person cannot use Connect, because their user is archived or is not internal.')
        if not user.has_group('connect.group_user'):
            raise UserError('That person does not have Connect access yet. Give it to them first.')
        if config.company_id not in user.company_ids:
            raise UserError('That person is not in the company of this plan.')
        check_seat_count(self._endpoints())

    def _check_device(self):
        address = clean_sip_address(self.sip_address)
        if not address:
            raise UserError(words.NEEDS_THEIR_PHONE)
        if not re.fullmatch(SIP_ADDRESS, address):
            raise UserError(words.SIP_SHAPE)
        return address

    def _check_caller(self):
        row = self.caller_number_id
        if not row:
            raise UserError(words.NEEDS_CALLER)
        if row.config_id != self.config_id or not row.listed:
            raise UserError(words.CALLER_GONE)
        return row

    def _seat(self, caller):
        """The seat this setup added, if it still holds exactly the address and caller ID shown here."""
        endpoint = self.endpoint_id.sudo()
        if not (endpoint and endpoint.active and endpoint.config_id == self.config_id
                and endpoint.user_id == self.user_id and endpoint.endpoint_type == 'sipaccount'
                and (endpoint.identity, endpoint.caller_id) == (self._check_device(), caller.e164)):
            raise UserError(words.PHONE_CHANGED)
        return endpoint

    # Moving between steps
    def action_continue(self):
        self._authorize(steps=('1', '2', '3'))
        if not self._fresh():
            return self._open()
        if self.step == '1':
            self._check_person()
            phone = self._endpoints().filtered(lambda seat: seat.endpoint_type == 'sipaccount')
            if phone and not self.sip_address:
                self._store({'sip_address': phone.identity})
            self._record('1', '%s, on %s.' % (self.user_id.name, self.config_id.name))
        elif self.step == '2':
            self._record('2', words.PERSON_CALLER_NOTE % {'number': last4(self._check_caller().e164)})
        else:
            self._check_person()
            endpoint = seat_endpoint(self.env, self.config_id, self.user_id,
                                     self._check_device(), self._check_caller().e164)
            self._store({'endpoint_id': endpoint.id})
            self._record('3', words.PERSON_PHONE_SET % {'phone': sip_shown(endpoint.identity)})
        self._store({'step': str(int(self.step) + 1), 'notice': False})
        return self._open()

    def action_back(self):
        self._authorize(steps=('2', '3', '4'))
        if self._fresh():
            self._rewind(str(int(self.step) - 1))
        return self._open()

    def action_read_numbers(self):
        """The numbers come from the phone service: this reads them, and only that."""
        self._authorize(steps=('2',))
        if not self._fresh():
            return self._open()
        told = self.config_id.action_sync_numbers()
        self._store({'binding': self._fingerprint()})
        told['params']['next'] = self._open()
        return told

    def action_finish(self):
        self._authorize(steps=('4',))
        if not self._fresh():
            return self._open()
        self._check_person()
        caller = self._check_caller()
        endpoint = self._seat(caller)
        # The only place a seat is approved here. Any other seat of theirs is switched off first.
        approve_seat(endpoint)
        caller.sudo().write({'user_ids': [(4, self.user_id.id)]})
        self._assign_line(self._connect_user(), self.config_id.tool_id)
        self._tell_they_were_added(caller)
        added = words.PERSON_ADDED % {
            'name': self.user_id.name, 'phone': sip_shown(endpoint.identity), 'caller': last4(caller.e164)}
        self._record('4', added)
        step_notes = dict(self.step_notes or {}, **{'try': {'since': fields.Datetime.to_string(fields.Datetime.now())}})
        self._store({'finished': True, 'sip_address': False, 'step_notes': step_notes})
        return self._open()

    def _tell_they_were_added(self, caller):
        """Tell the person, in their own panel and their inbox, that they can answer calls. Neither holds a number."""
        self.ensure_one()
        config, person = self.config_id, self.user_id
        person._bus_send('connect_apidaze_ready', {'line_key': config._line_key(), 'label': config.name})
        # Precedent: /mnt/19/odoo/addons/mail/models/mail_thread.py message_notify
        self.env['mail.thread'].message_notify(
            partner_ids=person.partner_id.ids, author_id=self._actor().partner_id.id,
            subject=config.name, body=html_escape(words.YOU_ARE_ADDED % {'plan': config.name, 'number': last4(caller.e164)}))

    def action_check_first_call(self):
        """Say what happened to the call the person was asked to try, from calls Connect already holds."""
        self._authorize(steps=('4',))
        if not self._fresh():
            return self._open()
        if not self.finished:
            raise UserError('This person has not been added yet.')
        person, since = self.user_id, ((self.step_notes or {}).get('try') or {}).get('since')
        # A parked or refused call has rung nobody, and one the stored route took rang without Connect, so calls
        # are found by plan, number and time, then kept when they concern this person or never rang through Connect.
        rows = self.env['connect.apidaze.inbound'].sudo().search([
            ('config_id', '=', self.config_id.id), ('create_date', '>=', since),
            ('number_id', '=', self.caller_number_id.id)], order='id desc')
        mine = rows.filtered(lambda row: person in row.rung_user_ids or row.answered_user_id == person
                             or row.state == 'parked' or row.ending in ('refused', 'stored'))
        step_notes = dict(self.step_notes or {})
        step_notes['try'] = {'since': since, 'result': self._try_sentence(mine[:1])}
        self._store({'step_notes': step_notes})
        return self._open()

    def _try_sentence(self, row):
        """One sentence for the newest call that rang this person, or for there being none."""
        if not row:
            return words.TRY_NOTHING % {'number': last4(self.caller_number_id.e164)}
        if row.answered_user_id == self.user_id:
            when = fields.Datetime.context_timestamp(self, row.answered_at)
            return words.TRY_ANSWERED % {'name': self._first_name(), 'time': when.strftime('%H:%M')}
        if row.ending == 'stored':
            when = fields.Datetime.context_timestamp(self, row.create_date)
            return words.TRY_STORED % {'time': when.strftime('%H:%M')}
        if row.state == 'parked' or row.ending == 'refused':
            return words.TRY_NOT_CONFIRMED
        if row.state == 'open':
            return words.TRY_STILL_RINGING
        if self.endpoint_id.sudo().endpoint_type == 'sipaccount':
            # Only a browser join is recorded as an answer, so a SIP phone's pickup is not known.
            when = fields.Datetime.context_timestamp(self, row.create_date)
            return words.TRY_REACHED_SIP % {'time': when.strftime('%H:%M')}
        return words.TRY_UNANSWERED

    def action_open_outbound_switch(self):
        """Open Move calls out for this person on this plan."""
        self._authorize(steps=('4',))
        if not self.finished:
            raise UserError('This person has not been added yet.')
        return self.env['connect.apidaze.outbound.switch']._open_for(self.config_id, self.user_id)

    def _connect_user(self):
        ConnectUser = self.env['connect.user'].sudo().with_context(active_test=False)
        connect_user = ConnectUser.search([('user', '=', self.user_id.id)], limit=1)
        if connect_user and not connect_user.active:
            raise UserError('This person\'s Connect user is archived. Restore it first.')
        return connect_user or ConnectUser.create({'user': self.user_id.id})

    @api.model
    def _service_for(self, connect_user, adapter):
        """The one live service this person could use for a stored selection, or a refusal."""
        companies = connect_user.user.company_ids.ids
        tools = self.env['connect.tool'].sudo().search(
            [('adapter', '=', adapter), '|', ('company_id', '=', False), ('company_id', 'in', companies)], limit=2)
        if len(tools) != 1:
            labels = dict(connect_user._fields['originate_provider']._description_selection(self.env))
            raise UserError(NO_SERVICE % labels.get(adapter, adapter))
        return tools

    @api.model
    def _assign_line(self, connect_user, tool):
        """Give this person a line on TOOL, leaving what they use today exactly where it is.

        The mirror on assignment rows writes the stored selections from the rows, and clears
        one with no row behind it. So a person with no rows first gets explicit rows for what
        is stored, in the same create as the new one, which goes last. Then, if a selection
        they had or the first line they had moved, this refuses, and the whole step rolls
        back.

        Nothing here writes a stored selection. A person with none has it filled in only when
        this row is their first active voice row, because the mirror does that for every such
        row and connect.user.tool has no other way. Skipping the mirror would not hold: the next
        change to any of their rows writes the same value. What calls use is the row in either
        case, and they had no provider for it to take over from.
        """
        connect_user, tool = connect_user.sudo(), tool.sudo()
        rows = connect_user.tool_assignment_ids
        own = rows.filtered(lambda row: row.tool_id == tool)
        if own:
            if own.role != 'active' or own.use not in ('voice', 'both'):
                raise UserError(OTHER_ROLE)
            return own
        voice, message = connect_user.originate_provider, connect_user.message_provider
        first_voice, first_message = connect_user.first_tool('voice'), connect_user.first_tool('message')
        new = []
        if not rows:
            if voice and voice == message and voice != tool.adapter:
                new.append({'tool_id': self._service_for(connect_user, voice).id, 'use': 'both', 'sequence': 10})
            else:
                if voice and voice != tool.adapter:
                    new.append({'tool_id': self._service_for(connect_user, voice).id, 'use': 'voice', 'sequence': 10})
                if message:
                    new.append({'tool_id': self._service_for(connect_user, message).id, 'use': 'message',
                                'sequence': 10 + 10 * len(new)})
        last = max(rows.mapped('sequence') + [row['sequence'] for row in new] + [0])
        new.append({'tool_id': tool.id, 'use': 'voice', 'sequence': last + 10})
        created = self.env['connect.user.tool'].sudo().create(
            [dict(row, user_id=connect_user.id, role='active') for row in new])
        connect_user.invalidate_recordset(['originate_provider', 'message_provider', 'tool_assignment_ids'])
        # An empty voice selection may fill in, by the mirror, as above. A filled one may not move.
        if ((voice and connect_user.originate_provider != voice)
                or connect_user.message_provider != message
                or (first_voice and connect_user.first_tool('voice') != first_voice)
                or (first_message and connect_user.first_tool('message') != first_message)):
            raise UserError(WOULD_TAKE_OVER)
        return created[-1]
