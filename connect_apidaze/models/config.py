from datetime import timedelta
import logging

from odoo import _, api, fields, models
from odoo.tools import html_escape
from odoo.exceptions import AccessError, ValidationError, UserError
from ..tools import dial_policy, words
from ..tools.client import DEFAULT_BUDGET, MAX_RING_SECONDS, Client, ProviderError, fetch_route, number
from ..tools.parameters import API_KEY, SECRET, parameter_key, credential
from ..tools.policy import (
    SCRIPT_GETS_PER_MINUTE, SIP_ADDRESS, browser_identity, digest, listed_numbers, matches, script_fingerprint,
    script_row, xml)
import secrets
import time
import uuid
import re

_logger = logging.getLogger(__name__)


CREDENTIALS_IN_USE = ('This application has calls that are still open. '
                      'Its credentials can change once those calls have finished.')
DIALING_REFUSED = 'Calling is turned on only by the last step of Set up calling.'
CALLBACK_DERIVED = ('Connect works this out by reading the address back from the phone service. '
                    'Use the first step of Set up calling.')
SCRIPT_NOT_ON_A_COPY = 'This database is a copy, so it does not ask the phone service about its connection.'
SCRIPT_NO_ANSWER = 'Connect could not read the connection from the phone service, so nothing was changed. Try again later.'
SCRIPT_WORDS = {
    'no_script': 'The phone service has no connection set up on this application yet. Ask your provider to finish creating it.',
    'many_scripts': 'The phone service lists more than one connection on this application, and Connect does not '
                    'guess which to use. Nothing was changed. Ask your provider to check it.',
    'unexpected_shape': 'The phone service answered in a form Connect does not recognize, so nothing was changed. '
                        'Ask for it to be checked.',
}
SCRIPT_CHANGED = 'The connection changed after you read it, so nothing was changed. Read it again and check it.'
SCRIPT_UNSURE = ('Connect could not confirm the change, so it kept what it had. The phone service may or may not have '
                 'taken it. Calls cannot use an address Connect did not keep. Read it again and try again.')
SCRIPT_MOVE_UNSURE = ('Connect could not confirm the change. The phone service has either the old address or the new '
                      'one, and calls reach this database on both. Read it again and try again.')
SCRIPT_NOT_HTTPS = ('The public address of this database must start with https before it can be connected. '
                    'Set it under Connect in Settings.')
SCRIPT_CALLS_OPEN = 'This application has calls that are still open. Its connection can change once those calls have finished.'
ROUTE = '/connect_apidaze/xml/%d/'

# Only code in this process can hold this object, so no request can claim to be the
# company deck's last step by sending a context value. See _turn_on_dialing.
_DECK_FINISH = object()

# Only the lab's shell path holds this object, so a browser seat is approved there and nowhere else:
# no form, no RPC and no context value a request sends can stand in for it.
BROWSER_APPROVAL = object()

# Only code in this process can hold this object, so readiness and first-call times are written by
# apidaze_ready and by the inbound row that records an answerer, and by nothing a request can send.
_READINESS = object()
READINESS_FIELDS = ('ready_at', 'mic_ok', 'first_call_at')
# What a number's stored route is made from, on an application and on a seat.
STORED_ROUTE_FIELDS = frozenset({
    'enabled', 'dial_enabled', 'ring_limit', 'talk_limit', 'destination_scope', 'callback_hash',
    'script_readback_hash'})
STORED_ROUTE_SEAT_FIELDS = frozenset({
    'config_id', 'user_id', 'endpoint_type', 'identity', 'caller_id', 'approved', 'active'})

# What the account check reports, and which of those let calling be turned on.
ACCOUNT_PASSING = ('ok', 'address')
HEALTH_STATES = [('unknown', 'Not checked'), ('ok', 'Working'), ('route', 'Calls cannot reach this database'),
                 ('account', 'Account problem'), ('address', 'Older address'),
                 ('ledger', 'Calls missing from the history')]
ACCOUNT_READ_STATES = {'unauthorized': 'credentials', 'http_error': 'refused', 'unreachable': 'unreachable',
                       'unknown': 'unclear', 'absent': 'unclear'}


class Configuration(models.Model):
    _name = 'connect.apidaze.config'
    _description = 'APIdaze company application (no stored secrets)'

    name = fields.Char(required=True, help='Name the application is listed under.')
    company_id = fields.Many2one('res.company', required=True, ondelete='restrict',
        help='Company this application places calls for.')
    tool_id = fields.Many2one('connect.tool', required=True, ondelete='restrict',
        help='Connect line this application provides.')
    application_hash = fields.Char(groups='base.group_system', copy=False,
        help='SHA256 of the API key entered in Settings. One application can be configured only once.')
    enabled = fields.Boolean(default=False, help='Whether this application is in use.')
    dial_enabled = fields.Boolean(
        string='Calling turned on', default=False, readonly=True, copy=False,
        help='Whether people can place calls on this application. Only the last step of Set up '
             'calling turns it on, and only Turn off calling or a change of key turns it off. '
             'Turned off, it stops new calls. Ending and cleaning up calls already placed do not use it.')
    profile_binding = fields.Char(groups='base.group_system',
        help='Retired. Kept untouched on older records and never read.')
    customer_identity = fields.Char(required=True, default=lambda self: str(uuid.uuid4()), copy=False,
        help='Random identifier this application gives itself towards the phone service.')
    duration_limit = fields.Integer(default=60, required=True,
        help='Retired. Kept untouched on older records and never read; the talk limit replaces it.')
    ring_limit = fields.Integer(
        string='Ring limit (seconds)', default=dial_policy.DEFAULT_RING, required=True,
        help='How long your SIP phone may ring, and then how long the number you called may ring. '
             'Starts at 30 seconds; you can change it.')
    answer_window = fields.Integer(
        string='Answer window (seconds)', required=True,
        default=dial_policy.DEFAULT_ANSWER_WINDOW,
        help='How long after you press Call answering your SIP phone still connects the call. '
             'It cannot be shorter than the ring limit. Starts at 60 seconds; you can change it.')
    talk_limit = fields.Integer(
        string='Talk limit (seconds)', default=dial_policy.DEFAULT_TALK, required=True,
        help='How long a connected call may run. If the Call Duration Limit in Connect is set and '
             'is smaller, that one applies. Starts low at 60 seconds. You can change it.')
    destination_scope = fields.Selection(
        [(dial_policy.NORTH_AMERICA, 'North America'), (dial_policy.ANYWHERE, 'Any country')],
        string='Who this line can call', default=dial_policy.NORTH_AMERICA, required=True,
        help='North America leaves out emergency and service numbers, 900, 976 and high-cost area '
             'codes. Any country adds international numbers, keeps all of those out, and may cost '
             'far more, depending on what this account allows and charges. Starts at North '
             'America; you can change it.')
    calls_per_user_hour = fields.Integer(
        string='Calls per person per hour', default=dial_policy.DEFAULT_CALLS_PER_USER_HOUR, required=True,
        help='The most calls one person may start in an hour, counted across all their lines. '
             'Starts at 60; you can change it.')
    calls_per_config_day = fields.Integer(
        string='Calls per application per day', default=dial_policy.DEFAULT_CALLS_PER_CONFIG_DAY, required=True,
        help='The most calls this application may start in 24 hours. '
             'Starts at 1000; you can change it.')
    callback_ready = fields.Boolean(
        string='Connected', compute='_compute_callback_ready', store=True, readonly=True,
        help='Whether the carrier was last read back holding this application\'s address with the '
             'stored bearer. Only the first step of Set up calling can make this true.')
    callback_hash = fields.Char(groups='base.group_system', copy=False,
        help='SHA256 of the bearer in this application\'s address. The bearer itself is never stored.')
    script_readback_hash = fields.Char(groups='base.group_system', copy=False,
        help='The stored bearer\'s SHA256 at the moment the carrier was read back holding that bearer.')
    callback_configured = fields.Boolean(
        string='Callback bearer set', compute='_compute_callback_configured',
        help='Whether the SHA256 of a callback bearer is stored. The bearer and its hash are never shown.')
    region = fields.Selection([(x, x) for x in (
        'US-EAST', 'US-WEST', 'EU-CENTRAL', 'EU-WEST', 'AP-SOUTHEAST')],
        required=True, default='US-EAST', help='Region of the phone service the application lives in.')
    script_get_minute = fields.Integer(groups='base.group_system', copy=False,
        help='The minute the script fetch count below belongs to.')
    script_get_count = fields.Integer(groups='base.group_system', copy=False,
        help='How many times script fetches asked the carrier about a call in that minute.')
    health_state = fields.Selection(
        HEALTH_STATES, default='unknown', required=True, readonly=True, copy=False,
        help='What the last health check found. Administrators are told once each time it changes.')
    health_checked_at = fields.Datetime(
        readonly=True, copy=False, help='When the health check last ran for this plan.')
    provider_contact_email = fields.Char(
        copy=False, help="The phone service contact who is emailed when the health check finds a problem. "
                         'Leave empty to tell only this plan\'s administrators.')
    _customer_unique = models.Constraint('UNIQUE(customer_identity)', 'Use a dedicated customer identity.')
    _application_hash_unique = models.Constraint('UNIQUE(application_hash)', 'Application already configured.')

    @api.depends('callback_hash', 'script_readback_hash')
    def _compute_callback_ready(self):
        for rec in self:
            rec.callback_ready = bool(rec.callback_hash and rec.script_readback_hash == rec.callback_hash)

    @api.depends('callback_hash')
    def _compute_callback_configured(self):
        for rec in self:
            rec.callback_configured = bool(rec.callback_hash)

    @api.model_create_multi
    def create(self, vals_list):
        if any(values.get('dial_enabled') for values in vals_list):
            raise ValidationError(DIALING_REFUSED)
        if any('callback_ready' in values for values in vals_list):
            raise ValidationError(CALLBACK_DERIVED)
        # Stated, so that a default in the request's context cannot turn it on either.
        return super().create([dict(values, dial_enabled=False) for values in vals_list])

    def write(self, values):
        if values.get('dial_enabled') and self.env.context.get('connect_apidaze_deck_finish') is not _DECK_FINISH:
            raise ValidationError(DIALING_REFUSED)
        if 'callback_ready' in values:
            raise ValidationError(CALLBACK_DERIVED)
        if {'company_id', 'tool_id', 'customer_identity', 'region'} & values.keys():
            if self.env['connect.apidaze.intent'].sudo().search_count([('config_id', 'in', self.ids)]):
                raise ValidationError(_('An application with call intents cannot be reassigned.'))
        if 'company_id' in values and self.env['connect.apidaze.number'].sudo().search_count(
                [('config_id', 'in', self.ids)], limit=1):
            raise ValidationError(_('An application with numbers cannot move to another company.'))
        if 'customer_identity' in values and any(rec._credentials_set() for rec in self):
            raise ValidationError(_('Remove the saved credentials before changing the customer identity.'))
        if 'application_hash' in values and any(
                rec.sudo().application_hash and rec._has_open_intents() for rec in self):
            raise ValidationError(CREDENTIALS_IN_USE)
        result = super().write(values)
        if STORED_ROUTE_FIELDS & values.keys():
            self.env['connect.apidaze.number'].sudo().search([('config_id', 'in', self.ids)])._store_route()
        return result

    @api.constrains('tool_id', 'company_id', 'callback_hash', 'script_readback_hash', 'application_hash')
    def _check_config(self):
        for rec in self:
            if rec.tool_id.adapter != 'apidaze' or rec.tool_id.company_id != rec.company_id:
                raise ValidationError(_('APIdaze tool and configuration company must match.'))
            if rec.callback_hash and not re.fullmatch('[a-f0-9]{64}', rec.callback_hash):
                raise ValidationError(_('Store only the SHA256 of a random 32-byte bearer.'))
            if rec.script_readback_hash and not re.fullmatch('[a-f0-9]{64}', rec.script_readback_hash):
                raise ValidationError(_('Store only the SHA256 of a random 32-byte bearer.'))
            if rec.application_hash and not re.fullmatch('[a-f0-9]{64}', rec.application_hash):
                raise ValidationError(_('Store only the SHA256 of the API key.'))

    @api.constrains('customer_identity')
    def _check_identity(self):
        for rec in self:
            try:
                if str(uuid.UUID(rec.customer_identity)) != rec.customer_identity:
                    raise ValueError()
            except (ValueError, TypeError, AttributeError):
                raise ValidationError(_('Customer identity must be a canonical UUID.')) from None

    @api.constrains('ring_limit', 'answer_window', 'talk_limit', 'calls_per_user_hour', 'calls_per_config_day')
    def _check_limits(self):
        for rec in self:
            if not 1 <= rec.ring_limit <= MAX_RING_SECONDS:
                raise ValidationError('The ring limit must be between 1 and %d seconds.' % MAX_RING_SECONDS)
            if rec.answer_window < rec.ring_limit:
                # A phone still ringing after the window closes could be answered and connect nothing.
                raise ValidationError(words.ANSWER_WINDOW_SHORT)
            if rec.talk_limit < 1:
                raise ValidationError(_('The talk limit must be at least 1 second.'))
            if rec.calls_per_user_hour < 1 or rec.calls_per_config_day < 1:
                raise ValidationError(_('A call limit must be at least 1 call. To stop calls, turn the application off.'))

    def _authorize_custody(self, endpoint, owner, cleanup=False):
        self.ensure_one()
        endpoint.ensure_one()
        owner.ensure_one()
        owner = owner.with_user(owner.id)
        if (endpoint.config_id != self or endpoint.user_id != owner
                or endpoint.company_id != self.company_id
                or self.tool_id.company_id != self.company_id
                or self.tool_id.adapter != 'apidaze'):
            raise AccessError(_('Application, company and owner binding mismatch.'))
        number(endpoint.caller_id)
        # A call's caller ID is the endpoint's or a number on this application, whoever holds
        # that number now: taking a number from a person must not stop their old calls closing.
        # Check this immutable intent binding before any credential parameter read, even
        # for cleanup after revocation (also detects an out-of-band reassignment).
        callers = {endpoint.caller_id} | set(self._number_rows().mapped('e164'))
        if self.env['connect.apidaze.intent'].sudo().search_count([
                ('endpoint_id', '=', endpoint.id),
                '|', '|', '|', '|',
                ('caller', 'not in', list(callers)), ('endpoint', '!=', endpoint.identity),
                ('user_id', '!=', owner.id), ('config_id', '!=', self.id),
                ('company_id', '!=', self.company_id.id)], limit=1):
            raise AccessError(_('Authorized caller binding mismatch.'))
        if not cleanup and self.env.uid != owner.id:
            raise AccessError(_('APIdaze actor must own the endpoint.'))
        if not cleanup and not (owner.active and not owner.share
                and owner.has_group('connect.group_user')
                and self.company_id in owner.company_ids
                and self._line_held_by(owner)
                and endpoint.approved and self.enabled):
            raise AccessError(_('APIdaze authority has been revoked.'))
        # Private callers must first authenticate the actor or a callback bearer.
        # Cleanup may retain custody after revocation, but only for this binding.

    def _line_held_by(self, owner):
        """Whether this application's tool is one of the owner's phone lines.

        The line is the owner's assignment row. Their stored click-to-call
        selection answers which provider a call with no line named goes to, and
        grants nothing here.
        """
        self.ensure_one()
        owner.ensure_one()
        connect_user = owner.sudo().connect_user
        return bool(connect_user and self.tool_id.company_id == self.company_id
                    and self.tool_id in connect_user.sudo()._phone_line_tools())

    def _talk_seconds(self):
        """How long a call may run now: the talk limit, or core's call limit when that is smaller."""
        self.ensure_one()
        return dial_policy.effective_talk(
            self.talk_limit, self.env['ir.config_parameter'].sudo().get_param('connect.call_duration_limit'))

    def _own_numbers(self, endpoint):
        """The person's own phone, every caller ID and every number on this application.

        Calling one of these reaches this application again or rings the person's own phone
        twice. Another person's ring number is not on it, so a colleague can be called.
        """
        self.ensure_one()
        return self._line_numbers() | {endpoint.caller_id}

    def _line_numbers(self):
        """Every caller ID and every number on this application: calling one reaches it again."""
        self.ensure_one()
        endpoints = self.env['connect.apidaze.endpoint'].sudo().search([('config_id', '=', self.id)])
        return set(endpoints.mapped('caller_id')) | set(self._number_rows().mapped('e164'))

    def _calls_today(self):
        """Calls started on this application in 24 hours: those people placed, and forward legs.

        A leg a person forwarded or added counts as part of those they placed: see _calls_since.
        """
        self.ensure_one()
        since = fields.Datetime.now() - timedelta(hours=24)
        ((legs,),) = self.env['connect.apidaze.inbound'].sudo()._read_group(
            [('config_id', '=', self.id), ('forwarded_at', '>=', since)], aggregates=['forward_legs:sum'])
        return self.env['connect.apidaze.intent']._calls_since(('config_id', '=', self.id), hours=24) + (legs or 0)

    def _forward_refusal(self, target):
        """The words that stop a callflow forwarding to TARGET now, or None."""
        self.ensure_one()
        return (dial_policy.refusal(target, self.destination_scope, self._line_numbers())
                or dial_policy.cap_refusal(0, 1, self._calls_today(), self.calls_per_config_day))

    def _ringable_phone(self, user):
        """The one approved SIP phone USER can be rung on for an incoming call, or None.

        Every part of a person's authority is read again here.
        """
        self.ensure_one()
        if (user.share or not user.has_group('connect.group_user') or not user.connect_user
                or not self._line_held_by(user)):
            return None
        endpoints = user.connect_user._apidaze_seat(self)
        return endpoints if len(endpoints) == 1 else None

    def _number_rows(self):
        """Every number on this application, listed or not, whoever holds it."""
        self.ensure_one()
        return self.env['connect.apidaze.number'].sudo().search([('config_id', '=', self.id)])

    def _caller_ids_for(self, owner, endpoint):
        """What this person may call from with this phone: its approved caller ID, then their numbers.

        The approved caller ID comes first because a call that names none uses it.
        """
        self.ensure_one()
        assigned = self._number_rows().filtered(lambda row: row.listed and owner in row.user_ids)
        return [endpoint.caller_id] + [e164 for e164 in assigned.mapped('e164') if e164 != endpoint.caller_id]

    def action_sync_numbers(self):
        """Read this application's numbers from the carrier. An administrator's button."""
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_('Only a system administrator can read numbers from the carrier.'))
        self.check_access('write')
        return self.env['connect.apidaze.number']._sync_from_carrier(self)

    def _dial_refusal(self, destination, endpoint):
        """The words that refuse this call on this endpoint, on both legs, or None."""
        self.ensure_one()
        return dial_policy.refusal(destination, self.destination_scope, self._own_numbers(endpoint))

    def _has_open_intents(self):
        self.ensure_one()
        return bool(self.env['connect.apidaze.intent'].sudo().search_count([
            ('config_id', '=', self.id), ('state', '!=', 'completed')], limit=1)
            or self.env['connect.apidaze.inbound'].sudo().search_count([
                ('config_id', '=', self.id), ('state', 'in', ('parked', 'open'))], limit=1))

    def _credentials_set(self):
        """Which credentials are saved, from the rows alone: the values are never read here."""
        self.ensure_one()
        keys = {parameter_key(self.customer_identity, name): name for name in (API_KEY, SECRET)}
        rows = self.env['ir.config_parameter'].sudo().search_read(
            [('key', 'in', list(keys)), ('value', '!=', '')], ['key'])
        return {keys[row['key']] for row in rows}

    def _check_credential_change(self, api_key=None, secret=None):
        """Refuse a bad or unsafe change in words that never repeat what was typed."""
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_('Only a system administrator can change APIdaze credentials.'))
        try:
            if api_key:
                credential(api_key)
            if secret:
                credential(secret)
            Client(api_key or 'unchanged', secret or 'unchanged')
        except (ValueError, ProviderError):
            raise ValidationError(_('That API key or secret has characters or a length APIdaze '
                                  'cannot use. Check it and enter it again.')) from None
        saved = self._credentials_set()
        # The first entry after an upgrade is not a change. It is also the only way
        # back for a call left open under the retired per-endpoint secret.
        if ((api_key and API_KEY in saved) or (secret and SECRET in saved)) and self._has_open_intents():
            raise ValidationError(CREDENTIALS_IN_USE)
        if api_key and self.sudo().search_count([
                ('application_hash', '=', digest(api_key)), ('id', '!=', self.id)], limit=1):
            raise ValidationError(_('That API key is already saved on another APIdaze application.'))

    def _store_credentials(self, api_key=None, secret=None):
        """The only write path for credentials. A value left empty keeps what is saved."""
        self.ensure_one()
        self._check_credential_change(api_key, secret)
        parameters = self.env['ir.config_parameter'].sudo()
        if api_key:
            parameters.set_param(parameter_key(self.customer_identity, API_KEY), api_key)
            self.sudo().write({'application_hash': digest(api_key)})
        if secret:
            parameters.set_param(parameter_key(self.customer_identity, SECRET), secret)

    def _remove_credentials(self):
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_('Only a system administrator can change APIdaze credentials.'))
        if self._credentials_set() and self._has_open_intents():
            raise ValidationError(CREDENTIALS_IN_USE)
        parameters = self.env['ir.config_parameter'].sudo()
        for name in (API_KEY, SECRET):
            parameters.set_param(parameter_key(self.customer_identity, name), False)
        self.sudo().write({'application_hash': False})

    def _credentials(self):
        """Read per operation through get_param so that Vault can resolve them.

        Callers authorize first: sudo visibility and parameter names grant nothing.
        """
        self.ensure_one()
        parameters = self.env['ir.config_parameter'].sudo()
        try:
            return (credential(parameters.get_param(parameter_key(self.customer_identity, API_KEY))),
                    credential(parameters.get_param(parameter_key(self.customer_identity, SECRET))))
        except Exception:
            raise UserError(_('APIdaze credentials unavailable. A system administrator '
                            'enters them in Settings.')) from None

    def _client(self, endpoint, owner, allow_disabled=False, budget=DEFAULT_BUDGET):
        self.ensure_one()
        self._authorize_custody(endpoint, owner, allow_disabled)
        if not allow_disabled and not self._dialing_on():
            raise UserError(_('Calling is not turned on for this line yet. '
                            'An administrator finishes setting it up first.'))
        return Client(*self._credentials(), budget=budget)

    def _placing_client(self, endpoint, owner, budget=DEFAULT_BUDGET):
        """The client for a new ordinary call. Custody stays. Calling turned on does not."""
        self.ensure_one()
        self._authorize_custody(endpoint, owner, False)
        if not self._line_ready():
            raise UserError(
                _('This line has no callback address ready, so no call was placed.'))
        return Client(*self._credentials(), budget=budget)

    def _credentials_saved(self):
        """Whether both credentials exist, from the rows alone. What runs on its own asks this first."""
        self.ensure_one()
        return self._credentials_set() == {API_KEY, SECRET}

    def _script_get_allowed(self):
        """Count one script fetch's GET, and say whether it is within this minute's limit.

        A plain atomic count, since workers share nothing else. Commits with the caller.
        """
        self.ensure_one()
        self.env.cr.execute("""
            UPDATE connect_apidaze_config
               SET script_get_count = CASE WHEN script_get_minute = %(minute)s
                                           THEN COALESCE(script_get_count, 0) + 1 ELSE 1 END,
                   script_get_minute = %(minute)s
             WHERE id = %(id)s
         RETURNING script_get_count
        """, {'minute': int(time.time() // 60), 'id': self.id})
        return self.env.cr.fetchone()[0] <= SCRIPT_GETS_PER_MINUTE

    def _line_key(self):
        """This application's line, as the panel knows it."""
        self.ensure_one()
        return 'apidaze:%d' % self.id

    def _line_ready(self):
        """Whether an ordinary call can be placed or a first incoming ring can start.

        Calling turned on is separate.
        """
        self.ensure_one()
        return bool(self.enabled and self.callback_ready and self.callback_hash)

    def _dialing_on(self):
        """Whether a new call may be placed. Ending or cleaning up a call never asks this."""
        self.ensure_one()
        return bool(self.dial_enabled and self.enabled and self.callback_ready and self.callback_hash)

    def _turn_on_problem_codes(self, pending=None, account=None):
        """What stops calling being turned on, in the order they are checked. Empty means nothing does.

        A plan has a phone when one SIP phone or browser seat on it is approved, or when PENDING, the one
        setup is about to approve, is an active one on it. ACCOUNT is a result of `_check_account` the caller
        already holds, so the carrier is asked only when none is given.
        """
        self.ensure_one()
        codes = []
        if (account or self._check_account())[0] not in ACCOUNT_PASSING:
            codes.append('account')
        Endpoint = self.env['connect.apidaze.endpoint'].sudo()
        seat = pending.sudo().exists() if pending else Endpoint
        about_to_ring = seat.active and seat.config_id == self and seat.endpoint_type in RINGS_FIRST
        if not (about_to_ring or Endpoint.search_count([
                ('config_id', '=', self.id), ('endpoint_type', 'in', RINGS_FIRST), ('approved', '=', True)], limit=1)):
            codes.append('phone')
        return codes

    def _turn_on_problems(self, pending=None, account=None):
        """The words for each thing that stops calling being turned on. Empty means it can be.

        The account is read at most once, and not at all when ACCOUNT is given.
        """
        self.ensure_one()
        account = account or self._check_account()
        return [words.TURN_ON_WORDS[code] % {'words': account[1]} if code == 'account' else words.TURN_ON_WORDS[code]
                for code in self._turn_on_problem_codes(pending, account)]

    def _turn_on_dialing(self, account=None):
        """The only way on, for the last step of Set up calling. A person never calls it directly."""
        problems = self._turn_on_problems(account=account)
        if problems:
            raise ValidationError(problems[0])
        return self.with_context(connect_apidaze_deck_finish=_DECK_FINISH).write({'dial_enabled': True})

    def action_turn_off_calling(self):
        """Stop new calls. A call already placed can still be ended and cleaned up."""
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_('Only a system administrator can turn calling off.'))
        self.write({'dial_enabled': False})
        return True

    # The connection: the address the carrier fetches a call's script from.
    def _script_client(self):
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_('Only a system administrator can read or change the connection.'))
        if self.env['ir.config_parameter'].sudo().get_param('database.is_neutralized'):
            raise UserError(SCRIPT_NOT_ON_A_COPY)
        try:
            return Client(*self._credentials())
        except ProviderError:
            raise UserError(SCRIPT_NO_ANSWER) from None

    def _script_base(self):
        """The start of this application's address, or an empty string when there is no public https address."""
        self.ensure_one()
        base = self.env['connect.settings']._callback_url('apidaze')
        return base + ROUTE % self.id if base else ''

    def _read_script(self):
        """What the carrier holds now, in full. Keep it in memory: it may carry another service's secret."""
        client = self._script_client()
        try:
            return script_row(client.external_scripts())
        except ProviderError as error:
            raise UserError(SCRIPT_WORDS.get(error.code, SCRIPT_NO_ANSWER)) from None

    def _note_script_readback(self, row):
        """Record whether this read shows our address with our bearer. Returns that answer."""
        self.ensure_one()
        config = self.sudo()
        base, url = self._script_base(), row['url']
        ours = bool(base and isinstance(url, str) and url.startswith(base)
                    and matches(url[len(base):], config.callback_hash))
        # Our bearer at an older address leaves the record alone: calls still arrive, and nothing new is proved.
        if ours or not self._held_base(url):
            config.write({'script_readback_hash': config.callback_hash if ours else False})
        return ours

    def _connect_script(self, seen):
        """Point the carrier at this database's address, resending the texting address it already holds.

        SEEN is the fingerprint of what the person looked at and confirmed. An address the carrier holds
        that carries our bearer elsewhere is moved and keeps the bearer; connecting again at the same
        address replaces it. Returns the address sent, which is never stored, and what a read afterwards
        found, or None if that read failed. Only an answer to that read makes this application connected.
        """
        self.ensure_one()
        client = self._script_client()
        if self._has_open_intents():
            raise UserError(SCRIPT_CALLS_OPEN)
        base = self._script_base()
        if not base:
            raise UserError(SCRIPT_NOT_HTTPS)
        row = self._read_script()
        if script_fingerprint(row) != seen:
            raise UserError(SCRIPT_CHANGED)
        held, bearer = self._held(row['url'])
        # Moving to another address keeps the bearer, so both addresses reach this database throughout.
        moving = bool(held and held != base)
        if not moving:
            bearer = secrets.token_urlsafe(32)
        try:
            client.update_external_script(row['id'], base + bearer, row['sms_url'])
        except ProviderError:
            raise UserError(SCRIPT_MOVE_UNSURE if moving else SCRIPT_UNSURE) from None
        if not moving:
            self.sudo().write({'callback_hash': digest(bearer), 'script_readback_hash': False})
        try:
            after = self._read_script()
        except UserError:
            return base + bearer, None
        self._note_script_readback(after)
        return base + bearer, after

    def _held(self, url):
        """(address up to our route, our bearer) from the address the carrier holds, or two empty strings.

        Only an https address that carries our bearer on our route counts: it is the one calls still come to.
        Keep the bearer in memory.
        """
        self.ensure_one()
        marker = ROUTE % self.id
        if not isinstance(url, str) or not url.startswith('https://') or marker not in url:
            return '', ''
        head, tail = url.split(marker, 1)
        bearer = tail.split('?')[0].split('#')[0]
        return (head + marker, bearer) if matches(bearer, self.sudo().callback_hash) else ('', '')

    def _held_base(self, url):
        """The start of the address the carrier holds, up to our route and before the bearer, or an empty string."""
        return self._held(url)[0]

    def _script_state(self, url):
        """'ok', 'address' or 'connection' from the address the carrier holds, judged by bearer and not host.

        Our route and our bearer on it mean calls still come to this database. A different host, for
        example after the public address moved, only means it is an older address.
        """
        self.ensure_one()
        held = self._held_base(url)
        if not held:
            return 'connection'
        return 'ok' if held == self._script_base() else 'address'

    def _read_account(self):
        """Read the account and say what it shows: (state, words, held). Writes nothing and turns nothing off.

        It reads validates, numbers and externalscripts. Callers authorize first, as with credentials.
        HELD is the start of the address the carrier holds when the state is ok or address, else empty.
        """
        self.ensure_one()
        config = self.sudo()
        if not config._credentials_saved():
            return 'skipped', words.ACCOUNT_WORDS['skipped'], ''
        try:
            client = Client(*config._credentials())
            client.validates()
            numbers_raw = client.numbers()
            scripts_raw = client.external_scripts()
        except (UserError, ProviderError) as error:
            state = ACCOUNT_READ_STATES.get(getattr(error, 'code', None), 'credentials')
            return state, words.ACCOUNT_WORDS[state], ''
        try:
            if not listed_numbers(numbers_raw):
                return 'attention', words.ACCOUNT_WORDS['attention'], ''
        except ProviderError:
            return 'unclear', words.ACCOUNT_WORDS['unclear'], ''
        try:
            url = script_row(scripts_raw)['url']
        except ProviderError as error:
            state = 'connection' if error.code == 'no_script' else 'unclear'
            return state, words.ACCOUNT_WORDS[state], ''
        state = config._script_state(url)
        return state, words.ACCOUNT_WORDS[state], config._held_base(url) if state in ACCOUNT_PASSING else ''

    def _check_account(self):
        """What the account shows, as (state, words)."""
        return self._read_account()[:2]

    def action_add_person(self):
        """The Add a person button: open that deck on this plan."""
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_('Only a system administrator can add a person.'))
        action = self.env['ir.actions.act_window']._for_xml_id('connect_apidaze.action_apidaze_person_onboarding')
        return dict(action, context={'default_config_id': self.id})

    # The health check
    def _probe_route(self, base):
        """Whether a fetch of the script address BASE reaches Odoo and is answered as the route answers.

        A random token of a bearer's length stands for it, so the answer is the terminal script and the request is
        not a call.
        """
        self.ensure_one()
        if not base:
            return False
        try:
            status, content_type, body = fetch_route(base + secrets.token_urlsafe(32))
        except ProviderError:
            return False
        return status == 200 and content_type.split(';')[0].strip() == 'text/xml' and body == xml()

    def _ledger_stuck_count(self):
        """How many of this plan's calls the call history was given up on."""
        self.ensure_one()
        return sum(self.env[model].sudo().search_count([('config_id', '=', self.id), ('ledger_stuck', '=', True)])
                   for model in ('connect.apidaze.intent', 'connect.apidaze.inbound'))

    def _probe_state(self):
        """(state, words) for this plan: the address the carrier holds, the account, the call history.

        The address fetched is the one the carrier holds when the account check reads one, since that is
        where calls go, and the current address when it reads none.
        """
        self.ensure_one()
        values = {'plan': self.name}
        account, sentence, held = self._read_account()
        current = self._script_base()
        if not self._probe_route(held or current):
            return 'route', words.PROBE_WORDS['route'] % values
        if account not in ACCOUNT_PASSING:
            return 'account', words.PROBE_WORDS['account'] % dict(values, detail=sentence)
        if held and held != current:
            return 'address', words.PROBE_WORDS['address'] % values
        if self._ledger_stuck_count():
            return 'ledger', words.PROBE_WORDS['ledger'] % values
        return 'ok', words.PROBE_WORDS['ok'] % values

    def _health_recipients(self):
        """The people of this company who administer Connect."""
        self.ensure_one()
        admins = self.env.ref('connect.group_admin').sudo().all_user_ids
        return admins.filtered(lambda user: self.company_id in user.company_ids and user.active).partner_id

    def _tell_health(self, sentence):
        """One message to the plan's administrators and one email to the provider's contact, if there is one.

        Both leave once the caller's transaction commits.
        """
        self.ensure_one()
        partners = self._health_recipients()
        if partners:
            # Precedent: /mnt/19/odoo/addons/mail/models/mail_thread.py message_notify
            self.env['mail.thread'].sudo().message_notify(
                partner_ids=partners.ids, subject=self.name, body=html_escape(sentence))
        if self.provider_contact_email:
            # Precedent: /mnt/19/odoo/addons/mail/models/mail_mail.py send_after_commit
            self.env['mail.mail'].sudo().create({
                'subject': self.name, 'body_html': '<p>%s</p>' % html_escape(sentence),
                'email_to': self.provider_contact_email, 'auto_delete': True}).send_after_commit()

    def _probe(self):
        """Check this plan once and tell people when what it found is not what it found last time.

        The address and the account are read holding no lock. A script fetch counts on this
        row, so what was found is written, and the telling queued, in one short commit of its own.
        """
        self.ensure_one()
        state, sentence = self._probe_state()
        config_id = self.id

        def record(env):
            env[self._name].flush_model(['health_state'])
            env.cr.execute('SELECT health_state FROM connect_apidaze_config WHERE id=%s FOR UPDATE', [config_id])
            row = env.cr.fetchone()
            if not row:
                return
            config = env[self._name].sudo().browse(config_id)
            config.write({'health_state': state, 'health_checked_at': fields.Datetime.now()})
            if state != row[0] and (row[0] != 'unknown' or state != 'ok'):
                config._tell_health(sentence)
        self.env['connect.apidaze.intent']._transaction(record)

    @api.model
    def _cron_probe(self):
        """Check every plan that has calling on. A copy asks nobody anything."""
        if self.env['ir.config_parameter'].sudo().get_param('database.is_neutralized'):
            return
        for config in self.sudo().search([('dial_enabled', '=', True)]):
            try:
                config._probe()
            except Exception as exc:
                _logger.warning('APIdaze plan %s not health checked: %s', config.id, type(exc).__name__)

    def action_retry_ledger(self):
        """The Write the waiting calls again button: give every call the history was given up on a fresh start."""
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_('Only a system administrator can write the waiting calls again.'))
        for model in ('connect.apidaze.intent', 'connect.apidaze.inbound'):
            self.env[model].sudo().search([('config_id', '=', self.id), ('ledger_stuck', '=', True)]).write(
                {'ledger_stuck': False, 'ledger_attempts': 0, 'ledger_retry_at': False})
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {
            'title': 'Call history', 'message': words.LEDGER_RETRIED, 'sticky': False, 'type': 'success'}}

    def action_check_account(self):
        """The Check the account button: say what the account shows, and change nothing."""
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_('Only a system administrator can check the account.'))
        state, sentence = self._check_account()
        kind = 'success' if state == 'ok' else 'warning' if state in ('attention', 'address', 'skipped') else 'danger'
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {
            'title': 'Account check', 'message': sentence, 'sticky': False, 'type': kind}}


# The kinds of seat that can ring first for a person's calls.
RINGS_FIRST = ('sipaccount', 'browser')


class Endpoint(models.Model):
    _name = 'connect.apidaze.endpoint'
    _description = 'The phone or browser seat that rings first for one person on one APIdaze application'
    _rec_name = 'identity'

    config_id = fields.Many2one('connect.apidaze.config', required=True, ondelete='restrict',
        help='Application this phone belongs to.')
    company_id = fields.Many2one(related='config_id.company_id', store=True)
    user_id = fields.Many2one('res.users', required=True, ondelete='restrict',
        help='Person whose calls ring this phone first.')
    active = fields.Boolean(
        default=True,
        help='An archived phone is never rung and never used for a new call. A phone is archived when its '
             'number or caller ID changes after calls were placed on it, so those calls can still be closed.')
    endpoint_type = fields.Selection([('sipaccount', 'SIP account'), ('browser', 'In the browser')],
                                     required=True, default='sipaccount',
        help="A SIP account is the phone a person's calls ring first. In the browser rings the person's "
             'Connect phone panel instead, with no handset. A browser seat is approved from the shell only.')
    identity = fields.Char(required=True, string='Phone',
        help="The SIP address the phone service shows for this phone, like name@domain. A browser seat's "
             'address is made from its person and cannot be changed.')
    caller_id = fields.Char(required=True, help='Number shown to the people this phone calls.')
    approved = fields.Boolean(default=False,
        help="Lets this SIP phone or browser seat ring first for this person's calls and ring for calls to "
             'their numbers. Only a system administrator sets it, and can switch it off at any time. '
             "Switching a browser seat off stops it ringing. It does not stop the person's browser using the "
             "application's key, which only changing the key does. A browser seat is approved from the "
             'shell only, because approving it hands the application key to that browser.')
    ready_at = fields.Datetime(
        readonly=True, copy=False,
        help="When this person's phone panel last said it was ready to answer. The browser reports this, "
             'so it is shown only and unlocks nothing.')
    mic_ok = fields.Boolean(
        readonly=True, copy=False,
        help="Whether this person's browser last allowed the microphone. Shown only.")
    first_call_at = fields.Datetime(
        readonly=True, copy=False, index=True,
        help='When this person first answered a call in their browser on this seat. Connect records it from the call '
             'itself. A SIP phone never has one, because Connect cannot see it pick up.')

    def _refuse_browser_approval(self, vals_list):
        """Refuse an approval that would hand the application key to a browser, unless the shell path holds the sentinel."""
        if self.env.context.get('connect_apidaze_browser_approval') is BROWSER_APPROVAL:
            return
        for vals in vals_list:
            for rec in self or [self.browse()]:
                kind = vals.get('endpoint_type') or rec.endpoint_type or 'sipaccount'
                approving = vals.get('approved') or (rec.approved and 'endpoint_type' in vals)
                if kind == 'browser' and approving and not (rec.approved and rec.endpoint_type == 'browser'):
                    raise AccessError(_('A browser seat is approved from the shell only.'))

    @api.model_create_multi
    def create(self, vals_list):
        self._refuse_browser_approval(vals_list)
        self._refuse_readiness_write(vals_list)
        # A browser seat's address is the person's own, whatever the caller sent.
        vals_list = [dict(vals, identity=browser_identity(vals['user_id']))
                     if vals.get('endpoint_type') == 'browser' and vals.get('user_id') else vals
                     for vals in vals_list]
        rows = super().create(vals_list)
        rows._store_routes()
        return rows

    def _store_routes(self):
        """Rewrite the stored route of every number on these seats' applications."""
        configs = self.sudo().config_id
        if configs:
            self.env['connect.apidaze.number'].sudo().search([('config_id', 'in', configs.ids)])._store_route()

    def _refuse_readiness_write(self, vals_list):
        """Refuse a write of what the browser claims or the call recorded, unless the code that owns it holds the sentinel."""
        if self.env.context.get('connect_apidaze_readiness') is _READINESS:
            return
        if any(name in vals for vals in vals_list for name in READINESS_FIELDS):
            raise AccessError(_('Readiness and first-call times are recorded by Connect, not typed.'))

    def write(self, values):
        self._refuse_browser_approval([values])
        self._refuse_readiness_write([values])
        if {'user_id', 'endpoint_type', 'identity'} & values.keys():
            if len(self) > 1 and 'browser' in {values.get('endpoint_type')} | set(self.mapped('endpoint_type')):
                return all([rec.write(values) for rec in self])
            # Deriving the address on every write makes a change of person a change of address, which
            # takes the approval away below.
            if len(self) == 1 and (values.get('endpoint_type') or self.endpoint_type) == 'browser':
                owner = values.get('user_id') or self.user_id.id
                values = dict(values, identity=browser_identity(owner))
        if {'config_id', 'user_id', 'caller_id', 'identity', 'endpoint_type'} & values.keys():
            if self.env['connect.apidaze.intent'].sudo().search_count([('endpoint_id', 'in', self.ids)]):
                raise ValidationError(_('An endpoint with call intents cannot be reassigned.'))
        if any(rec[name] != values[name] for rec in self for name in ('identity', 'caller_id') if name in values):
            # No call was ever placed on it, or the write above would have refused. A new address or
            # caller ID is a different phone, so what was approved goes.
            values = dict(values, approved=False)
        if any(rec[name] != values[name] for rec in self for name in ('identity', 'caller_id', 'endpoint_type')
               if name in values):
            # A different phone or kind of seat has not said it is ready and has taken no call.
            values = dict(values, ready_at=False, mic_ok=False, first_call_at=False)
        configs = self.sudo().config_id
        result = super().write(values)
        if STORED_ROUTE_SEAT_FIELDS & values.keys():
            self._store_routes()
            if 'config_id' in values:
                self.env['connect.apidaze.number'].sudo().search([('config_id', 'in', configs.ids)])._store_route()
        return result

    def action_open_outbound_switch(self):
        """The Make calls go out here button: open Move calls out for this person on this plan."""
        self.ensure_one()
        return self.env['connect.apidaze.outbound.switch']._open_for(self.config_id, self.user_id)

    def _note_first_call(self, when):
        """Record when this person first answered a call on this seat. Later answers move nothing."""
        self.ensure_one()
        if not self.first_call_at:
            self.sudo().with_context(connect_apidaze_readiness=_READINESS).write({'first_call_at': when})

    def _seat_conflict(self):
        """Whether this person already has another approved seat on this plan, a browser seat being one of the two.

        A person has one seat that rings first. Two SIP phones are told apart by the lookup, as before.
        """
        self.ensure_one()
        self.flush_model(['config_id', 'user_id', 'approved', 'active', 'endpoint_type'])
        self.env.cr.execute("""
            SELECT 1 FROM connect_apidaze_endpoint
             WHERE id != %s AND config_id = %s AND user_id = %s AND approved AND active
               AND endpoint_type IN ('sipaccount', 'browser')
               AND (endpoint_type = 'browser' OR %s)
             LIMIT 1""", [self.id, self.config_id.id, self.user_id.id, self.endpoint_type == 'browser'])
        return bool(self.env.cr.fetchone())

    def _seat_taken(self):
        """Whether another approved SIP phone on this plan has this address, whatever the case of its letters."""
        self.ensure_one()
        self.flush_model(['config_id', 'approved', 'active', 'endpoint_type', 'identity'])
        self.env.cr.execute("""
            SELECT 1 FROM connect_apidaze_endpoint
             WHERE id != %s AND config_id = %s AND approved AND active AND endpoint_type = 'sipaccount'
               AND lower(identity) = lower(%s)
             LIMIT 1""", [self.id, self.config_id.id, self.identity])
        return bool(self.env.cr.fetchone())

    @api.constrains('endpoint_type', 'identity', 'caller_id', 'user_id', 'company_id', 'approved',
                    'config_id', 'active')
    def _check_endpoint(self):
        for rec in self:
            if rec.endpoint_type == 'sipaccount' and not re.fullmatch(SIP_ADDRESS, rec.identity or ''):
                raise ValidationError(_('Use an owned SIP account, without URI parameters.'))
            if rec.endpoint_type == 'browser' and rec.identity != browser_identity(rec.user_id.id):
                raise ValidationError(_('A browser seat belongs to its own person.'))
            try:
                number(rec.caller_id)
            except Exception:
                raise ValidationError(_('The caller ID must be E.164.')) from None
            if rec.endpoint_type == 'sipaccount' and rec.approved and rec.active and rec._seat_taken():
                raise ValidationError(words.SEAT_TAKEN)
            if rec.endpoint_type in RINGS_FIRST and rec.approved and rec.active and rec._seat_conflict():
                raise ValidationError(words.ONE_SEAT)
            if rec.company_id not in rec.user_id.company_ids:
                raise ValidationError(_('Endpoint owner must belong to its company.'))
