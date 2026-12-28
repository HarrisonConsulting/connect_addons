"""Set up calling, one step at a time, in plain words: your account, your line, your SIP phone, then on.

The step, the step notes and the fingerprint are held by the server. What is typed for the
credentials never reaches a column: the inputs are not stored and go straight to the one
write path. Only the last step can turn calling on, and it approves the SIP phone added in
step 3. Every sentence a person reads comes from tools/words.py.
"""
import hashlib
import json
import re

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import hmac

from ..tools import words
from ..tools.parameters import API_KEY, SECRET
from ..models.config import ACCOUNT_PASSING
from ..tools.policy import SIP_ADDRESS, script_fingerprint, shown_address
from ..tools.privacy import last4, sip_shown


STEPS = [('1', '1 · Your account'), ('2', '2 · Your line'), ('3', '3 · Your SIP phone'), ('4', '4 · Turn on calling')]
SELECTION = frozenset({'company_id', 'config_id', 'plan_name'})
TYPED = ('api_key_input', 'secret_input')
INPUTS = SELECTION | set(TYPED) | {'entered_by', 'confirm_replace', 'caller_number_id', 'sip_address'}
STARTED_OVER = 'Something changed while this was open, so setup went back to the start. Nothing was lost.'
ENTERED_BY = [('customer', 'Someone at our company'), ('provider', 'Our phone service provider')]
# The account states that still read the connection, so the person can see where calls go.
READS_CONNECTION = ACCOUNT_PASSING + ('attention', 'connection')


def deck_actor(model, what):
    """The real person, who must be an active system administrator. sudo and context change nothing."""
    actor = model.env.user.with_user(model.env.uid)
    if (not model.env.is_system() or not actor.has_group('base.group_system')
            or not actor.active or actor.share or actor._is_public()):
        raise AccessError('Only a system administrator can %s.' % what)
    return actor


def clean_sip_address(text):
    """A SIP address as people paste it: no spaces, no sip: in front, the domain in lower case.

    The user part keeps the spelling it was given, because the carrier may tell capitals apart there.
    Two phones whose user parts differ only in case are one phone to the seat rule.
    """
    text = re.sub(r'\s', '', text or '')
    text = re.sub(r'(?i)^sip:', '', text)
    user, at, domain = text.partition('@')
    return user + at + domain.lower()


def seat_endpoint(env, config, user, identity, caller_id):
    """USER's SIP phone on CONFIG with this address and caller ID, made or changed; never approved here.

    An address or caller ID that changed, on a seat with any call on it, is a new seat: the old one is
    archived, so what it placed can still be closed. One with no call changes in place, and the change
    clears its approval.
    """
    Endpoint = env['connect.apidaze.endpoint'].sudo()
    found = Endpoint.search([('config_id', '=', config.id), ('user_id', '=', user.id),
                             ('endpoint_type', '=', 'sipaccount')])
    if len(found) > 1:
        raise UserError(words.MANY_PHONES)
    if found and (found.identity, found.caller_id) == (identity, caller_id):
        return found
    if found and env['connect.apidaze.intent'].sudo().search_count([('endpoint_id', '=', found.id)], limit=1):
        found.write({'active': False, 'approved': False})
        found = Endpoint.browse()
    if found:
        found.write({'identity': identity, 'caller_id': caller_id})
        return found
    return Endpoint.create({'config_id': config.id, 'user_id': user.id, 'endpoint_type': 'sipaccount',
                            'identity': identity, 'caller_id': caller_id})


def seats_of(env, config, user):
    """USER's active SIP phones and browser seats on CONFIG."""
    if not config or not user:
        return env['connect.apidaze.endpoint']
    return env['connect.apidaze.endpoint'].sudo().search(
        [('config_id', '=', config.id), ('user_id', '=', user.id),
         ('endpoint_type', 'in', ('sipaccount', 'browser'))])


def check_seat_count(seats):
    """At most one SIP phone, so the address typed has one phone to change."""
    if len(seats.filtered(lambda seat: seat.endpoint_type == 'sipaccount')) > 1:
        raise UserError(words.MANY_PHONES)


def approve_seat(endpoint):
    """Approve ENDPOINT and switch off the person's seat of the other kind on its plan, so one rings first."""
    others = seats_of(endpoint.env, endpoint.config_id, endpoint.user_id).filtered(
        lambda seat: seat != endpoint and seat.approved)
    others.write({'approved': False})
    endpoint.write({'approved': True})


class ApidazeOnboarding(models.TransientModel):
    _name = 'connect.apidaze.onboarding'
    _inherit = ['connect.apidaze.provider']
    _description = 'Set up calling for a company'

    company_id = fields.Many2one(
        'res.company', string='Company', required=True, default=lambda self: self.env.company,
        help='The company this plan is for.')
    config_id = fields.Many2one(
        'connect.apidaze.config', string='Your plan', ondelete='cascade',
        default=lambda self: self.env['connect.apidaze.config'].search(
            [('company_id', '=', self.env.company.id)], order='id', limit=1),
        help='The plan to set up. Leave this empty and name a new one if you have none yet.')
    plan_name = fields.Char(
        string='Name for a new plan',
        help='A name your people will recognize. It is shown on the phone when someone has two lines.')
    step = fields.Selection(STEPS, default='1', required=True, readonly=True,
                            help='Where this setup has got to. Only the server moves it.')
    finished = fields.Boolean(readonly=True, help='Whether calling was turned on from this setup.')
    step_notes = fields.Json(default=lambda self: {}, readonly=True,
                           help='What each step found. It holds no key, secret, web address or phone number. It holds the SIP address of the phone added.')
    binding = fields.Char(readonly=True, help='A fingerprint of what the steps were done against.')
    notice = fields.Char(readonly=True, help='Why setup went back to the start, if it did.')
    summary = fields.Text(compute='_compute_summary', string='So far',
                          help='What each step found, in words.')
    api_key_input = fields.Char(
        string='API key', compute='_compute_typed', inverse='_inverse_typed', groups='base.group_system',
        help='Saved as a system parameter and never shown again. Leave empty to keep what is saved.')
    secret_input = fields.Char(
        string='API secret', compute='_compute_typed', inverse='_inverse_typed', groups='base.group_system',
        help='Saved as a system parameter and never shown again. Leave empty to keep what is saved.')
    api_key_saved = fields.Boolean(compute='_compute_saved', string='API key saved',
                                   help='Whether an API key is saved for this plan.')
    secret_saved = fields.Boolean(compute='_compute_saved', string='API secret saved',
                                  help='Whether an API secret is saved for this plan.')
    entered_by = fields.Selection(
        ENTERED_BY, string='Who is entering these',
        help='Only the customer or their provider types these. It is written down with this setup.')
    check_words = fields.Char(compute='_compute_account', string='The account check',
                              help='What the last check of your account found, in one sentence.')
    script_read = fields.Boolean(compute='_compute_account', help='Whether the address for calls has been read.')
    older_address = fields.Boolean(
        compute='_compute_account', help='Whether calls still arrive at an older web address of this database.')
    script_shown = fields.Char(compute='_compute_account', string='Calls on this account now go to',
                               help='With anything that looks like a secret hidden.')
    sms_shown = fields.Char(compute='_compute_account', string='Texts on this account go to',
                            help='With anything that looks like a secret hidden. Connect sends it back unchanged.')
    confirm_replace = fields.Boolean(
        string='Yes, send calls to this database',
        help='Nothing is changed at the phone service until this is ticked.')
    callback_ready = fields.Boolean(related='config_id.callback_ready', string='Connected',
                                    help='Whether the phone service was checked and is using this plan\'s address.')
    caller_number_id = fields.Many2one(
        'connect.apidaze.number', string='The number people see', ondelete='cascade',
        help='The number people see when you call. It comes from the numbers your provider assigned to your plan.')
    sip_address = fields.Char(
        string='SIP phone',
        help='The SIP address your phone service shows for your SIP phone, like name@domain. '
             'Connect rings it first and connects the call when you pick up.')
    endpoint_id = fields.Many2one(
        'connect.apidaze.endpoint', string='Your SIP phone on this plan', readonly=True, ondelete='set null',
        help='The SIP phone this setup is adding. Only the server sets it.')
    turn_on_words = fields.Char(compute='_compute_turn_on', string='Why calling cannot be turned on yet',
                                help='Empty when calling can be turned on.')
    dial_enabled = fields.Boolean(related='config_id.dial_enabled', string='Calling is on',
                                  help='Whether people can place calls on this plan.')

    # Who may do this
    def _actor(self):
        return deck_actor(self, 'set up calling for a company')

    def _authorize(self, steps=None):
        self.ensure_one()
        actor = self._actor()
        real = self.with_user(actor)
        real.check_access('read')
        real.check_access('write')
        if self.create_uid != actor:
            raise AccessError('Use your own setup window.')
        if self.company_id not in actor.company_ids or self.company_id not in real.env.companies:
            raise AccessError('That company is not available to you.')
        if self.config_id and self.config_id.company_id != self.company_id:
            raise AccessError('That plan belongs to another company.')
        if steps and self.step not in steps:
            raise UserError('This is not available at this step.')
        return real

    # What the client may write
    @api.model_create_multi
    def create(self, vals_list):
        self._actor()
        for vals in vals_list:
            if set(vals) - INPUTS:
                raise AccessError('Setup progress is kept by the server.')
        # Explicit values defeat default_step and default_step_notes sent in a request's context.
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
        # The cache still holds what was typed, and web_save reads the record back.
        self.invalidate_recordset(list(TYPED))
        for record in self:
            record._authorize()
            if set(vals) & SELECTION:
                record._rewind('1')
            elif any(vals.get(name) for name in TYPED):
                record._store({'binding': record._fingerprint()})
        return result

    def _compute_typed(self):
        for record in self:
            record.api_key_input = False
            record.secret_input = False

    def _inverse_typed(self):
        for record in self:
            api_key = (record.api_key_input or '').strip() or None
            secret = (record.secret_input or '').strip() or None
            if api_key or secret:
                record._authorize(steps=('1',))
                record._ensure_plan()._store_credentials(api_key, secret)

    # What the steps show
    @api.depends('config_id')
    def _compute_saved(self):
        for record in self:
            saved = record.config_id._credentials_set() if record.config_id else set()
            record.api_key_saved = API_KEY in saved
            record.secret_saved = SECRET in saved

    @api.depends('step_notes')
    def _compute_account(self):
        for record in self:
            item = (record.step_notes or {}).get('1') or {}
            record.check_words = item.get('note') or False
            record.script_read = bool(item.get('fingerprint'))
            record.older_address = bool(item.get('older'))
            record.script_shown = item.get('script') or False
            record.sms_shown = item.get('sms') or False

    @api.depends('step', 'config_id', 'endpoint_id', 'step_notes')
    def _compute_turn_on(self):
        for record in self:
            problems = []
            if record.config_id and record.step == '4':
                # What step 1 found, so reading this field never asks the carrier.
                item = (record.step_notes or {}).get('1') or {}
                account = (item.get('state') or 'unknown', item.get('note') or words.CHECK_UNCLEAR)
                problems = record.config_id._turn_on_problems(record.endpoint_id, account)
            record.turn_on_words = problems[0] if problems else False

    @api.depends('step_notes')
    def _compute_summary(self):
        for record in self:
            rows = []
            for step, label in STEPS:
                item = (record.step_notes or {}).get(step)
                rows.append('%s: %s' % (label, item['note'] if item else 'not done yet'))
            record.summary = '\n'.join(rows)

    # What the steps were done against
    def _store(self, vals):
        # Private: no context flag or RPC reaches the protected fields this way.
        return super(ApidazeOnboarding, self).write(vals)

    def _endpoints(self):
        """This administrator's SIP phones and browser seats on this plan, as the deck knows them."""
        return seats_of(self.env, self.config_id, self.create_uid)

    def _fingerprint(self):
        config = self.config_id.sudo()
        env = self.env(su=True)

        def keyed(value):
            return hmac(env, 'connect_apidaze.deck', value or '')
        data = [self.company_id.id, config.id]
        if config:
            # A phone is bound as its keyed digest, so no address is kept anywhere.
            data += [config.company_id.id, config.tool_id.id, config.customer_identity,
                     sorted(config._credentials_set()), config.application_hash or '',
                     config.callback_hash or '', config.script_readback_hash or '',
                     sorted(config._number_rows().filtered('listed').mapped('e164')),
                     [(row.endpoint_type, keyed(row.identity), row.caller_id, row.approved)
                      for row in self._endpoints().sorted('id')]]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def _rewind(self, step):
        step_notes = {key: value for key, value in (self.step_notes or {}).items() if int(key) < int(step)}
        self._store({'step': step, 'step_notes': step_notes, 'binding': self._fingerprint(), 'finished': False,
                     'notice': False, 'confirm_replace': False})
        if int(step) <= 2:
            # Back at the plan or the line, so whatever phone was being added is not this window's any more.
            self._store({'endpoint_id': False})

    def _fresh(self):
        if self.binding and self.binding != self._fingerprint():
            self._rewind('1')
            self._store({'notice': STARTED_OVER})
            return False
        return True

    def _record(self, step, status, note, **details):
        step_notes = dict(self.step_notes or {})
        step_notes[step] = dict(details, status=status, note=note,
                              time=fields.Datetime.to_string(fields.Datetime.now()))
        self._store({'step_notes': step_notes, 'binding': self._fingerprint(), 'notice': False})

    def _status(self, step):
        return ((self.step_notes or {}).get(step) or {}).get('status')

    def _open(self):
        return {'type': 'ir.actions.act_window', 'name': 'Set up calling', 'res_model': self._name,
                'res_id': self.id, 'view_mode': 'form', 'views': [(False, 'form')], 'target': 'new',
                'context': {'allowed_company_ids': self.env.companies.ids}}

    # Moving between steps
    def action_continue(self):
        self._authorize(steps=('1', '2', '3'))
        if not self._fresh():
            return self._open()
        if getattr(self, '_leave_step_' + self.step)() is False:
            return self._open()
        self._store({'step': str(int(self.step) + 1), 'notice': False})
        return self._open()

    def action_back(self):
        self._authorize(steps=('2', '3', '4'))
        if self._fresh():
            self._rewind(str(int(self.step) - 1))
        return self._open()

    # Step 1: the account. Continue saves the key and secret and checks the account at once.
    def _ensure_plan(self):
        """The plan this setup is for. A new one is made once, from the name given."""
        if not self.config_id:
            name = (self.plan_name or '').strip()
            if not name:
                raise UserError(words.NEEDS_PLAN)
            tool = self.env['connect.tool'].sudo().create(
                {'name': name, 'adapter': 'apidaze', 'company_id': self.company_id.id})
            config = self.env['connect.apidaze.config'].create(
                {'name': name, 'tool_id': tool.id, 'company_id': self.company_id.id})
            self._store({'config_id': config.id})
        return self.config_id

    def _leave_step_1(self):
        config = self._ensure_plan()
        if config._credentials_set() != {API_KEY, SECRET}:
            raise UserError(words.NEEDS_BOTH)
        if not self.entered_by:
            raise UserError(words.NEEDS_WHO)
        return self._check_account()

    def _check_account(self):
        """Check the account, show where calls go if that is the problem, and say whether step 1 is done."""
        config = self.config_id
        check = config._check_account()
        details = {'state': check[0], 'entered_by': self.entered_by}
        self._store({'confirm_replace': False})
        if check[0] in READS_CONNECTION:
            try:
                row = config._read_script()
            except UserError as error:
                # Said here, not raised, so the check that was just made is kept.
                self._record('1', 'failed', error.args[0], **details)
                return False
            config._note_script_readback(row)
            details.update(script=shown_address(row['url']), sms=shown_address(row['sms_url']),
                           fingerprint=script_fingerprint(row), older=config._script_state(row['url']) == 'address')
        return self._note_account(check, details)

    def _note_account(self, check, details):
        """Write down what the account check found, as (state, words). True when step 1 is done."""
        config = self.config_id
        state, sentence = check
        details = dict(details, state=state)
        # An older address keeps the line up and keeps this step open, where Connect again moves it.
        done = bool(state in ACCOUNT_PASSING and config.callback_ready and not details.get('older'))
        if done:
            self._read_numbers()
        self._record('1', 'checked' if done else ('read' if 'fingerprint' in details else 'failed'),
                     sentence or words.CHECK_UNCLEAR, **details)
        return done

    def _read_numbers(self):
        """Read the numbers the provider assigned, so step 2 has them. A failure is left for Check again to say."""
        try:
            self.config_id.action_sync_numbers()
        except UserError:
            pass

    def action_connect_script(self):
        self._authorize(steps=('1',))
        if not self._fresh():
            return self._open()
        seen = ((self.step_notes or {}).get('1') or {}).get('fingerprint')
        if not seen:
            raise UserError(words.READ_FIRST)
        if not self.confirm_replace:
            raise UserError(words.TICK_FIRST)
        url, after = self.config_id._connect_script(seen)
        self._store({'confirm_replace': False})
        if after is None:
            self._record('1', 'unconfirmed', words.CONNECT_UNCONFIRMED)
        else:
            # The new address is read back, and the account is checked again by itself.
            self._note_account(self.config_id._check_account(), {
                'entered_by': self.entered_by, 'script': shown_address(after['url']),
                'sms': shown_address(after['sms_url']), 'fingerprint': script_fingerprint(after),
                'older': self.config_id._script_state(after['url']) == 'address'})
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {
            'title': 'Your new address',
            'message': 'Connect already gave this address to the phone service, so you do not have to copy it '
                       'unless your provider asks. It is shown only this once and is never stored. Keep it '
                       'private: anyone who has it can ask about your calls. %s' % url,
            'type': 'warning', 'sticky': True, 'next': self._open()}}

    # Step 2: the line. The number people see comes from the numbers the provider assigned.
    def _check_caller(self):
        row = self.caller_number_id
        if not row:
            raise UserError(words.NEEDS_CALLER)
        if row.config_id != self.config_id or not row.listed:
            raise UserError(words.CALLER_GONE)
        return row

    def _leave_step_2(self):
        row = self._check_caller()
        self._record('2', 'chosen', words.CALLER_NOTE % {'number': last4(row.e164)})

    def action_read_numbers(self):
        """The numbers come from the phone service: this reads them, and only that."""
        self._authorize(steps=('2',))
        if not self._fresh():
            return self._open()
        told = self.config_id.action_sync_numbers()
        self._store({'binding': self._fingerprint()})
        told['params']['next'] = self._open()
        return told

    # Step 3: your SIP phone. Its address is typed, and finishing approves it.
    def _check_device(self):
        address = clean_sip_address(self.sip_address)
        if not address:
            raise UserError(words.NEEDS_PHONE)
        if not re.fullmatch(SIP_ADDRESS, address):
            raise UserError(words.SIP_SHAPE)
        return address

    def _seat(self):
        """The seat this setup added, if it is still this administrator's on this plan as shown."""
        endpoint = self.endpoint_id.sudo()
        if not (endpoint and endpoint.active and endpoint.config_id == self.config_id
                and endpoint.user_id == self.create_uid
                and endpoint.endpoint_type == 'sipaccount'
                and endpoint.identity == self._check_device()
                and endpoint.caller_id == self._check_caller().e164):
            raise UserError(words.PHONE_CHANGED)
        return endpoint

    def _leave_step_3(self):
        identity = self._check_device()
        check_seat_count(self._endpoints())
        endpoint = seat_endpoint(self.env, self.config_id, self.create_uid, identity, self._check_caller().e164)
        self._store({'endpoint_id': endpoint.id})
        self._record('3', 'added', words.PHONE_SET % {'phone': sip_shown(endpoint.identity)})

    # Step 4: the only way calling is turned on.
    def action_finish(self):
        self._authorize(steps=('4',))
        if not self._fresh():
            return self._open()
        config = self.config_id
        account = config._check_account()
        problems = config._turn_on_problems(self.endpoint_id, account)
        if problems:
            raise UserError(problems[0])
        if not config.callback_ready:
            raise UserError(words.NOT_CONNECTED)
        endpoint = self._seat()
        approve_seat(endpoint)
        config._turn_on_dialing(account)
        config.write({'enabled': True})
        self._store({'finished': True, 'sip_address': False})
        self._record('4', 'on', words.CALLING_ON)
        return self._open()
