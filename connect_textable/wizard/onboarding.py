"""Set up Textable for one sender number, one step at a time.

1 Number, 2 Address, 3 Install in Textable, 4 Verify, 5 Done.

The wizard's own provider traffic is the optional read-only connection
check (step 1) and one verification text (step 4). It writes nothing to
Textable: the self webhook write (POST /api/users/{id}/webhook) is refused
as auth_failed for the number credential (2026-11-10), so the relay URL is
pasted into the Textable dashboard by hand. Step 3 mints that URL, shows it
once in the wizard, and never logs it.
"""
import hashlib
import json
import secrets
from urllib.parse import urlsplit

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..models.relay import discovery_key
from ..models.number import normalize_phone


STEPS = [('1', 'Number'), ('2', 'Address'), ('3', 'Install in Textable'),
         ('4', 'Verify'), ('5', 'Done')]
# Changing any of these sends the wizard back to its first step.
SELECTION = frozenset({'company_id', 'intended_account', 'number_id'})
INPUTS = SELECTION | {'test_recipient', 'relay_origin'}


class TextableOnboarding(models.TransientModel):
    _name = 'connect.textable.onboarding'
    _description = 'Set Up Textable'

    company_id = fields.Many2one('res.company', required=True,
                                 default=lambda self: self.env.company,
        help='Company the Textable account is connected for.')
    intended_account = fields.Char(string='Textable user ID',
        help='Textable user ID of the account being connected.')
    number_id = fields.Many2one(
        'connect.textable.number', string='Number', ondelete='set null',
        help='The Textable number to set up. Its Textable user gets the relay URL.')
    step = fields.Selection(STEPS, default='1', required=True, readonly=True,
        help='Setup step the wizard is on.')
    finished = fields.Boolean(readonly=True, help='Whether every setup step is done.')
    evidence = fields.Json(default=lambda self: {}, readonly=True,
        help='What each setup step read back from Textable.')
    binding = fields.Char(readonly=True,
        help='Fingerprint of the setup inputs the saved evidence belongs to.')
    summary = fields.Text(compute='_compute_summary', string='Progress',
        help='Progress of the setup, step by step.')
    tenant_host = fields.Char(compute='_compute_scope', string='Textable address',
        help='Address of the Textable account.')
    provider_name = fields.Char(compute='_compute_provider', string='Your provider',
                                help='The company that runs your Textable tenant, as entered in Textable Settings.')
    provider_url = fields.Char(compute='_compute_provider', string='Their website',
                               help="Your provider's web address, as entered in Textable Settings.")
    organization_id = fields.Char(compute='_compute_scope', string='Organization ID',
        help='Textable organization the account belongs to.')
    public_origin = fields.Char(compute='_compute_scope', help='Public address of this Odoo database.')
    actor_id = fields.Many2one('res.users', compute='_compute_scope', help='User running the setup.')
    sender = fields.Char(related='number_id.phone_number', string='Phone number')
    sender_account = fields.Char(related='number_id.textable_user_id', string='Number user ID')
    sender_active = fields.Boolean(related='number_id.active')
    assigned_users = fields.Many2many(related='number_id.user_ids')
    campaign_reference = fields.Char(related='number_id.campaign_reference')
    campaign_state = fields.Selection(related='number_id.campaign_state')
    hourly_cap = fields.Integer(related='number_id.hourly_cap')
    daily_cap = fields.Integer(related='number_id.daily_cap')
    recipient_daily_cap = fields.Integer(related='number_id.recipient_daily_cap')
    relay_origin = fields.Selection(
        selection='_selection_relay_origin', string='Public address',
        help='The address Textable posts messages to. Only this company\'s website '
             'domains and this database\'s own addresses are offered.')
    relay_host = fields.Char(compute='_compute_relay_host', string='Relay address',
        help='Address Textable sends messages to.')
    relay_url = fields.Char(
        string='Relay URL', readonly=True, copy=False, groups='base.group_system',
        help='Shown once, right after it is created. Odoo keeps only its hash.')
    test_recipient = fields.Char(
        string='Your mobile number',
        help='A phone you carry, in E.164 form. It gets one verification text.')
    verify_message_id = fields.Many2one('connect.message', readonly=True, copy=False,
        help='Test message sent to check delivery both ways.')
    relay_ready = fields.Boolean(
        compute='_compute_relay', string='Relay URL issued',
        help='The number\'s Textable user has a relay URL created in Odoo.')
    relay_rotated_at = fields.Datetime(compute='_compute_relay', string='Relay URL created',
        help='When the relay address was last created.')
    relay_issued_on = fields.Char(compute='_compute_relay', string='Relay host',
        help='Host the relay address was created on.')
    observed_organization = fields.Char(
        compute='_compute_relay', string='Organization ID from the echo',
        help='The organization id the verification echo carried, waiting for you to confirm it.')
    verify_status = fields.Selection(
        [('idle', 'Not sent'), ('waiting', 'Waiting for the echo'),
         ('confirm', 'Echo arrived'), ('verified', 'Verified'), ('failed', 'Not sent')],
        compute='_compute_relay', string='Verification', help='Where the delivery check stands.')

    # ------------------------------------------------------------------
    # Choices and computed facts
    # ------------------------------------------------------------------

    @api.model
    def _selection_relay_origin(self):
        # Every enabled company's addresses; each wizard accepts only its own
        # company's (_origins).
        return [(origin, '%s (%s)' % (urlsplit(origin).netloc, source))
                for origin, source in self.env['connect.settings'].sudo()
                ._textable_public_origins(self.env.companies)]

    def _origins(self):
        return dict(self.env['connect.settings'].sudo()._textable_public_origins(self.company_id))

    def _default_origin(self):
        origins = list(self._origins())
        return origins[0] if origins else False

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        if 'relay_origin' in fields_list and not values.get('relay_origin'):
            company = self.env['res.company'].browse(values.get('company_id')) or self.env.company
            origins = self.env['connect.settings'].sudo()._textable_public_origins(company)
            values['relay_origin'] = origins[0][0] if origins else False
        return values

    @api.depends('relay_origin')
    def _compute_relay_host(self):
        for record in self:
            record.relay_host = urlsplit(record.relay_origin).netloc if record.relay_origin else False

    @api.onchange('number_id', 'company_id')
    def _onchange_number(self):
        actor = self._actor()
        if self.company_id not in actor.company_ids or self.company_id not in self.env.companies:
            raise AccessError(_('The selected company is not available to this actor.'))
        if self.number_id:
            number = self.number_id.with_user(actor)
            number.check_access('read')
            if number.company_id != self.company_id:
                self.number_id = False
        self.intended_account = self.number_id.textable_user_id if self.number_id else False

    @api.depends('number_id', 'evidence', 'verify_message_id')
    def _compute_relay(self):
        configured = bool(self.env['connect.settings']._textable_organization_id())
        for record in self:
            relay = record._relay()
            record.relay_ready = bool(relay and relay.sudo().token_hash)
            record.relay_rotated_at = relay.rotated_at if relay else False
            record.relay_issued_on = (urlsplit(relay.sudo().public_origin).netloc
                                      if relay and relay.sudo().public_origin else False)
            observed = relay._textable_observed_organization() if relay and not configured else False
            record.observed_organization = observed
            status = ((record.evidence or {}).get('4') or {}).get('status')
            if status == 'verified':
                record.verify_status = 'verified'
            elif status == 'awaiting echo':
                record.verify_status = 'confirm' if observed or record._echo_arrived() else 'waiting'
            elif status == 'not sent':
                record.verify_status = 'failed'
            else:
                record.verify_status = 'idle'

    def _echo_arrived(self):
        """The verification text's echo reconciled its message (an
        organization id was configured, so the echo was journaled)."""
        message = self.verify_message_id.sudo()
        if not message:
            return False
        if message.message_sid:
            return True
        return bool(message.textable_send_key and self.env['connect.textable.send'].sudo().search_count(
            [('send_key', '=', message.textable_send_key), ('echo_message_uid', '!=', False)], limit=1))

    def _relay(self):
        account = self.number_id.textable_user_id
        if not account:
            return self.env['connect.textable.relay']
        return self.env['connect.textable.relay'].sudo().search(
            [('textable_user_id', '=', account)], limit=1)

    def _scope(self):
        settings = self.env['connect.settings']
        try:
            host = settings._textable_base_url()
        except UserError:
            host = False
        # Never expose a secret-bearing public URL, path, query or userinfo.
        try:
            parsed = urlsplit(settings._textable_public_url())
            origin = ('%s://%s' % (parsed.scheme, parsed.hostname)
                      if parsed.scheme in ('http', 'https') and parsed.hostname else False)
        except ValueError:
            origin = False
        return host, settings._textable_organization_id(), origin

    def _compute_provider(self):
        settings = self.env['connect.settings'].sudo()
        name = (settings.get_param('textable_provider_name') or '').strip()
        url = (settings.get_param('textable_provider_url') or '').strip() if name else ''
        for record in self:
            record.provider_name = name or False
            record.provider_url = url or False

    @api.depends('company_id')
    def _compute_scope(self):
        for record in self:
            record._actor()
            host, organization, origin = record._scope()
            record.tenant_host = host
            record.organization_id = organization
            record.public_origin = origin
            record.actor_id = self.env.user

    @api.depends('evidence')
    def _compute_summary(self):
        for record in self:
            rows = []
            for step, label in STEPS[:4]:
                item = (record.evidence or {}).get(step)
                rows.append('%s: %s' % (label, '%s, %s. %s' % (
                    item['status'], item['time'], item['note']) if item else 'not done yet'))
            record.summary = '\n'.join(rows)

    # ------------------------------------------------------------------
    # Authority and state
    # ------------------------------------------------------------------

    def _actor(self):
        # sudo/context must never turn a non-administrator into an administrator.
        actor = self.env.user.with_user(self.env.uid)
        if (not self.env.is_system() or not actor.has_group('base.group_system')
                or not actor.active or actor.share or actor._is_public()):
            raise AccessError(_('Only active system administrators may set up Textable.'))
        return actor

    def _authorize(self, steps=None, require_number=False):
        self.ensure_one()
        actor = self._actor()
        real = self.with_user(actor)
        real.check_access('read')
        real.check_access('write')
        if self.create_uid != actor:
            raise AccessError(_('Use your own setup wizard.'))
        if self.company_id not in actor.company_ids or self.company_id not in real.env.companies:
            raise AccessError(_('The selected company is not available to this actor.'))
        if steps and self.step not in steps:
            raise UserError(_('This action is not available at the current step.'))
        if self.number_id:
            number = self.number_id.with_user(actor)
            number.check_access('read')
            if number.company_id != self.company_id:
                raise AccessError(_('The number must belong to the selected company.'))
        elif require_number:
            raise UserError(_('Pick a number first.'))
        return real

    def _check_origin(self, vals):
        origin = vals.get('relay_origin')
        if origin and origin not in self._origins():
            raise UserError(_('Pick one of the listed addresses.'))

    @api.model_create_multi
    def create(self, vals_list):
        self._actor()
        for vals in vals_list:
            if set(vals) - INPUTS:
                raise AccessError(_('Setup state is maintained by the server.'))
        # Explicit defaults defeat default_step/default_evidence supplied by RPC context.
        records = super().create([dict(vals, step='1', finished=False, evidence={},
                                       binding=False, relay_url=False, verify_message_id=False)
                                  for vals in vals_list])
        offered = dict(self._selection_relay_origin())
        for record, vals in zip(records, vals_list):
            record._authorize()
            if vals.get('relay_origin') and vals['relay_origin'] not in offered:
                raise UserError(_('Pick one of the listed addresses.'))
            record._store({'intended_account': record.number_id.textable_user_id if record.number_id else False})
            if record.relay_origin not in record._origins():
                # A listed address of another enabled company (the form's default)
                # is replaced by this company's first address.
                record._store({'relay_origin': record._default_origin()})
        return records

    def write(self, vals):
        if set(vals) - INPUTS:
            raise AccessError(_('Setup state is maintained by the server.'))
        for record in self:
            record._authorize()
            record._fresh()
        result = super().write(vals)
        for record in self:
            record._authorize()
            record._check_origin(vals)
            if 'number_id' in vals:
                record._store({'intended_account': record.number_id.textable_user_id if record.number_id else False})
            if set(vals) & SELECTION:
                # Editing any selection requires recommitting it and all later steps.
                if record.relay_origin not in record._origins():
                    record._store({'relay_origin': record._default_origin()})
                record._rewind('1')
            elif 'relay_origin' in vals and int(record.step) > 2:
                record._rewind('2')
        return result

    def _store(self, vals):
        # Private method; no context flag or public RPC can bypass write protection.
        return super(TextableOnboarding, self).write(vals)

    def _rewind(self, step):
        evidence = {key: value for key, value in (self.evidence or {}).items()
                    if int(key) < int(step)}
        vals = {'step': step, 'evidence': evidence, 'binding': self._fingerprint(), 'finished': False,
                'relay_url': False}
        if int(step) <= 4:
            vals['verify_message_id'] = False
        self._store(vals)

    def _fingerprint(self):
        # Read as superuser: callers have authorized the actor, and a system
        # administrator outside the Connect groups cannot read assignments.
        number = self.number_id.sudo()
        data = [self.company_id.id, self.intended_account, self._scope(),
                self.env['connect.settings']._textable_public_url()]
        if number:
            data += [number.id, number.company_id.id, number.active,
                     number._credential_parameter_key('account_uid'),
                     number._credential_parameter_key('api_key'),
                     number.campaign_state, number.campaign_reference,
                     number.user_ids.ids, number.hourly_cap, number.daily_cap,
                     number.recipient_daily_cap]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def _fresh(self):
        if self.binding and self.binding != self._fingerprint():
            self._rewind('1')
            return False
        return True

    def _record(self, step, status, note):
        evidence = dict(self.evidence or {})
        evidence[step] = {'status': status, 'time': fields.Datetime.to_string(fields.Datetime.now()),
                          'note': note}
        self._store({'evidence': evidence, 'binding': self._fingerprint()})

    def _open(self):
        return {'type': 'ir.actions.act_window', 'name': 'Set up Textable',
                'res_model': self._name, 'res_id': self.id, 'view_mode': 'form',
                'target': 'new', 'context': {'allowed_company_ids': self.env.companies.ids}}

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    def action_continue(self):
        self._authorize(steps=('1', '2', '3', '4'))
        if not self._fresh():
            return self._open()
        if self.step == '1':
            self._authorize(require_number=True)
            if self.intended_account != self.number_id.textable_user_id:
                raise UserError(_('Pick the number again to refresh its Textable user.'))
            if not (self.intended_account or '').strip():
                raise UserError(_('This number has no Textable user ID. Add it on the number first.'))
            if not self.number_id.active:
                raise UserError(_('This number is archived. Restore it or pick another number.'))
            host, _organization, _origin = self._scope()
            if not host:
                raise UserError(_('Set the Textable address under Connect, Configuration, Textable, Settings first.'))
            self._record('1', 'done', 'Number picked.')
        elif self.step == '2':
            if not self.relay_origin or self.relay_origin not in self._origins():
                raise UserError(_('Pick one of the listed addresses.'))
            self._record('2', 'done', 'Address %s picked.' % self.relay_host)
        elif self.step == '3':
            if not self._relay().token_hash:
                raise UserError(_('Create the relay URL first, then paste it into Textable.'))
            self._record('3', 'done', 'Relay URL pasted into Textable (reported by you).')
        elif self.step == '4':
            if self.verify_status != 'verified':
                raise UserError(_('Send the verification text and wait for it to come back first.'))
        self._store({'step': str(int(self.step) + 1), 'relay_url': False})
        return self._open()

    def action_back(self):
        self._authorize(steps=('2', '3', '4', '5'))
        if not self._fresh():
            return self._open()
        self._rewind(str(int(self.step) - 1))
        return self._open()

    def action_finish(self):
        self._authorize(steps=('5',), require_number=True)
        if self._fresh():
            self._store({'finished': True, 'relay_url': False})
        return {'type': 'ir.actions.act_window_close'}

    # ------------------------------------------------------------------
    # Step 1: number
    # ------------------------------------------------------------------

    def action_check_connection(self):
        """One read-only GET with the number's token."""
        real = self._authorize(steps=('1',), require_number=True)
        if not self._fresh():
            return self._open()
        if not real.number_id.active:
            self._record('1', 'blocked', 'Archived number; nothing was checked.')
            return self._open()
        try:
            result = real.number_id._textable_client().probe()
        except UserError:
            self._record('1', 'blocked', 'The number\'s Textable credentials are missing.')
        else:
            http = result.http_status
            code = http if isinstance(http, int) and 100 <= http <= 599 else 'unknown'
            if result.outcome == 'accepted':
                self._record('1', 'connected', 'Textable accepted the number\'s token (HTTP %s).' % code)
            elif result.outcome in ('ambiguous', 'unreachable'):
                self._record('1', 'unknown', 'Textable did not answer clearly (HTTP %s).' % code)
            else:
                self._record('1', 'blocked', 'Textable refused the number\'s token (HTTP %s).' % code)
        return self._open()

    def action_create_number(self):
        real = self._authorize(steps=('1',))
        if not self._fresh():
            return self._open()
        real.env['connect.textable.number'].check_access('create')
        return real._number_tab()

    def _number_tab(self, number=None):
        # Odoo 19 core/browser/router.js: numeric action and optional numeric resId.
        action = self.env.ref('connect_textable.action_connect_textable_number')
        action.check_access('read')
        if type(action.id) is not int or action.id <= 0:
            raise UserError(_('The existing Numbers action is unavailable.'))
        url = '/odoo/action-%s' % action.id
        if number:
            number.check_access('read')
            if type(number.id) is not int or number.id <= 0:
                raise UserError(_('Select a saved number first.'))
            url += '/%s' % number.id
        # No close flag: the setup dialog stays open in its own tab.
        return {'type': 'ir.actions.act_url', 'url': url, 'target': 'new'}

    # ------------------------------------------------------------------
    # Step 3: relay URL
    # ------------------------------------------------------------------

    def action_issue_relay(self):
        """Create (or replace) the relay URL of the number's Textable user on
        the picked address, and show it once here."""
        real = self._authorize(steps=('3',), require_number=True)
        if not self._fresh():
            return self._open()
        if not real.number_id.active:
            raise UserError(_('Archived numbers cannot get a relay URL.'))
        if not self.relay_origin or self.relay_origin not in self._origins():
            raise UserError(_('Go Back and pick one of the listed addresses.'))
        url = real.env['connect.textable.relay']._textable_rotate(
            real.number_id.textable_user_id, origin=self.relay_origin)
        self._store({'relay_url': url})
        self._record('3', 'created', 'Relay URL created on %s.' % self.relay_host)
        return self._open()

    # ------------------------------------------------------------------
    # Step 4: verification
    # ------------------------------------------------------------------

    def action_verify_relay(self):
        """Send one verification text and wait for its echo on the number's
        relay URL. While no organization id is configured the echo names it;
        otherwise the echo confirms the relay reaches Odoo."""
        real = self._authorize(steps=('4',), require_number=True)
        if not self._fresh():
            return self._open()
        number = real.number_id
        if not number.active:
            raise UserError(_('Archived numbers cannot send a verification text.'))
        if not self._relay().token_hash:
            raise UserError(_('This number has no relay URL yet. Go Back and create it.'))
        recipient = normalize_phone(self.test_recipient or '')
        if not recipient:
            raise UserError(_('Enter your mobile number to receive the verification text.'))
        configured = bool(self.env['connect.settings']._textable_organization_id())
        body = 'Odoo relay check %s. No reply needed.' % secrets.token_hex(8).upper()
        Relay = self.env['connect.textable.relay']
        if not configured:
            Relay._textable_open_discovery(
                number.textable_user_id, discovery_key(number.phone_number, recipient, body))
        try:
            with real.env['connect.contact.gate'].with_company(
                    number.company_id)._wrapper_admission(
                    'textable', 'sms', recipient, sender=number.phone_number):
                message = real.env['connect.message']._textable_send(
                    recipient, body, sender_number=number, allow_unassigned=True)
        except Exception:
            if not configured:
                Relay._textable_close_discovery(number.textable_user_id)
            raise
        state = message.textable_state
        if state in ('sent_unconfirmed', 'unknown'):
            # An unknown outcome may still have gone out; it is never resent.
            self._store({'verify_message_id': message.id})
            self._record('4', 'awaiting echo', 'Verification text %s; waiting for it to come back '
                         'through Textable.' % ('sent' if state == 'sent_unconfirmed' else 'outcome unknown'))
        else:
            if not configured:
                Relay._textable_close_discovery(number.textable_user_id)
            self._store({'verify_message_id': False})
            self._record('4', 'not sent', 'Textable did not take the verification text (%s).'
                         % dict(message._fields['textable_state'].selection).get(state, state))
        return self._open()

    def action_refresh_relay(self):
        """Look again for the echo. With an organization id configured, the
        echo itself verifies the relay."""
        self._authorize(steps=('4',), require_number=True)
        if (self._fresh() and self.verify_status == 'confirm'
                and self.env['connect.settings']._textable_organization_id() and self._echo_arrived()):
            self._record('4', 'verified', 'The verification text came back through the relay URL.')
        return self._open()

    def action_confirm_organization(self):
        """Configure the organization id the verification echo carried."""
        self._authorize(steps=('4',), require_number=True)
        if not self._fresh():
            return self._open()
        settings = self.env['connect.settings']
        if settings._textable_organization_id():
            raise UserError(_('The organization id is already configured.'))
        if (self.evidence or {}).get('4', {}).get('status') != 'awaiting echo':
            raise UserError(_('Send the verification text from this wizard first.'))
        relay = self._relay()
        observed = relay._textable_observed_organization() if relay else False
        if not observed:
            raise UserError(_('The verification text has not come back yet. Refresh, or send it again.'))
        # The real actor is a system administrator (_authorize); Connect's own
        # groups are not required to store the id the echo carried.
        self.env['connect.settings'].sudo().set_param('textable_organization_id', observed)
        relay.sudo().write({'discovered_organization': False, 'discovered_at': False})
        self._record('4', 'verified', 'The verification text came back through the relay URL; '
                     'organization id confirmed.')
        return self._open()
