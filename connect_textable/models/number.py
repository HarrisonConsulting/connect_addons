import logging
import re

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from ..tools.parameters import parameter_key, credential

from ..tools.textable_client import (
    NANP_E164, TextableClient, last4)

_logger = logging.getLogger(__name__)

# The 10DLC campaign gate and the send and opt-out caps: system
# administrators only, like the connection test and the relay secret.
TEXTABLE_POLICY_FIELDS = (
    'campaign_state', 'campaign_reference', 'campaign_use_case',
    'hourly_cap', 'daily_cap', 'recipient_daily_cap', 'optout_hourly_cap')

# The campaign fields a registered campaign owns once it is projected onto a
# number, and the context key of the one writer allowed to change them.
PROJECTED_CAMPAIGN_FIELDS = (
    'campaign_state', 'campaign_reference', 'campaign_use_case', 'campaign_projected')
CAMPAIGN_PROJECTION_CONTEXT_KEY = 'connect_sms_campaign_projection'


def projection_allowed(env):
    """Whether ``env`` is the projection: the context key, set by server code
    running as the superuser. A client cannot supply it."""
    return bool(env.su and env.context.get(CAMPAIGN_PROJECTION_CONTEXT_KEY))

_NUMBER_FORMATTING = re.compile(r'[\s().-]')

# The 10DLC use case of a number, as the message categories it covers.
CAMPAIGN_USE_CASES = [
    ('unset', 'Not set'),
    ('transactional', 'Transactional'),
    ('marketing', 'Marketing'),
    ('mixed', 'Mixed: transactional and marketing'),
]


def normalize_phone(value):
    """Drop spaces, dots, dashes and parentheses; nothing else is guessed."""
    if not isinstance(value, str):
        return value
    return _NUMBER_FORMATTING.sub('', value)


class TextableNumber(models.Model):
    _name = 'connect.textable.number'
    _description = 'Textable Sender Number'
    _order = 'sequence, id'

    name = fields.Char(
        required=True,
        help='A label people recognize this number by.')
    active = fields.Boolean(
        default=True,
        help='Archived numbers neither send nor accept relay posts.')
    sequence = fields.Integer(
        default=10,
        help='The first assigned number in this order is a user\'s default sender.')
    company_id = fields.Many2one(
        'res.company', required=True, index=True,
        default=lambda self: self.env.company,
        help='Company that sends from this number.')
    phone_number = fields.Char(
        required=True, index=True,
        help='The DID in E.164 form, NANP only, for example +13125550123.')
    textable_user_id = fields.Char(
        string='Textable User ID', required=True,
        help='The Textable user that holds this number. Credentials must '
             'belong to this user, and relay posts must carry this id.')
    credential_parameter_prefix = fields.Char(
        string='Credential parameter prefix', compute='_compute_credential_parameter_prefix',
        help='Non-secret application configuration keys; this metadata grants no authority.')
    textable_policy_editable = fields.Boolean(
        compute='_compute_textable_policy_editable',
        help='Whether the current user may change the campaign and the caps: '
             'system administrators only.')
    textable_relay_configured = fields.Boolean(
        string='Relay URL Issued', compute='_compute_textable_relay',
        compute_sudo=True,
        help='Whether the Textable user of this number has a relay webhook '
             'secret. Relay posts for the user are refused until one is rotated in.')
    textable_relay_rotated_at = fields.Datetime(
        string='Relay URL Rotated', compute='_compute_textable_relay',
        compute_sudo=True,
        help='When the relay URL of this number\'s Textable user was last rotated.')
    campaign_state = fields.Selection(
        [('not_approved', 'Not approved'), ('approved', 'Approved')],
        string='10DLC Campaign', required=True, default='not_approved',
        help='Nothing is sent from this number until its 10DLC campaign is '
             'approved.')
    campaign_use_case = fields.Selection(
        CAMPAIGN_USE_CASES, string='Campaign Use Case', required=True, default='unset',
        help='The message categories the registered 10DLC campaign covers. A '
             'send whose category the use case does not cover is refused; '
             '"Not set" allows transactional sends only.')
    campaign_reference = fields.Char(
        string='Campaign Reference',
        help='The campaign id the registrar issued. Required once approved.')
    campaign_projected = fields.Boolean(
        string='Campaign Projected', readonly=True, copy=False,
        help='Set when a registered texting campaign wrote the campaign fields of '
             'this number. Edit them on the campaign: a direct change is refused.')
    user_ids = fields.Many2many(
        'connect.user', 'connect_textable_number_user_rel', 'number_id',
        'user_id', string='Assigned Users',
        help='Connect users who may send from this number.')
    hourly_cap = fields.Integer(
        default=30, required=True,
        help='Most sends from this number in any rolling hour.')
    daily_cap = fields.Integer(
        default=200, required=True,
        help='Most sends from this number in any rolling 24 hours.')
    recipient_daily_cap = fields.Integer(
        default=10, required=True,
        help='Most sends to one recipient from this company\'s Textable '
             'numbers in any rolling 24 hours.')
    optout_hourly_cap = fields.Integer(
        default=20, required=True,
        help='Most STOP/START keyword changes to the phone blacklist that '
             'relay posts for this number may make in any rolling hour. Only '
             'START is held back past it; every STOP is honoured and a burst '
             'of them is logged as a warning.')

    # A DID belongs to one Textable user: it is configured once, in one
    # company, so a send or a relay post never resolves to two records.
    _phone_unique = models.Constraint(
        'UNIQUE(phone_number)',
        'This number is already configured.',
    )
    _caps_positive = models.Constraint(
        'CHECK(hourly_cap > 0 AND daily_cap > 0 AND recipient_daily_cap > 0 '
        'AND optout_hourly_cap > 0)',
        'Send and opt-out caps must be positive.',
    )

    @api.depends('company_id', 'phone_number', 'textable_user_id')
    def _compute_credential_parameter_prefix(self):
        for rec in self:
            rec.credential_parameter_prefix = (rec._credential_parameter_key('account_uid').rsplit('.', 1)[0]
                                               if rec.id else False)

    def _credential_parameter_key(self, name):
        self.ensure_one()
        return parameter_key({'company': self.company_id.id, 'number': self.id,
                              'phone': self.phone_number,
                              'account': self.textable_user_id}, name)

    @api.depends_context('uid')
    def _compute_textable_policy_editable(self):
        self.textable_policy_editable = self.env.is_system()

    def _textable_check_policy_change(self, vals, current):
        """Refuse a change to the campaign or the caps by anyone but a
        system administrator. ``current`` maps each field to the values it
        is compared with."""
        if self.env.is_system():
            return
        changed = [
            name for name in TEXTABLE_POLICY_FIELDS
            if name in vals and any((value or False) != (vals[name] or False)
                                    for value in current(name))]
        if changed:
            raise AccessError(
                'Only system administrators can change the 10DLC campaign or the '
                'caps of a Textable number (%s).' % ', '.join(changed))

    @api.depends('textable_user_id')
    def _compute_textable_relay(self):
        Relay = self.env['connect.textable.relay'].sudo()
        relays = {
            relay.textable_user_id: relay for relay in Relay.search(
                [('textable_user_id', 'in', list(set(self.mapped('textable_user_id'))))])}
        for rec in self:
            relay = relays.get(rec.textable_user_id, Relay)
            rec.textable_relay_configured = bool(relay.token_hash)
            rec.textable_relay_rotated_at = relay.rotated_at

    @api.constrains('phone_number')
    def _check_phone_number(self):
        for rec in self:
            if not NANP_E164.match(rec.phone_number or ''):
                raise ValidationError(
                    'A Textable number must be a NANP number in E.164 form, '
                    'for example +13125550123.')

    @api.constrains('campaign_state', 'campaign_reference')
    def _check_campaign(self):
        for rec in self:
            if rec.campaign_state == 'approved' and not (rec.campaign_reference or '').strip():
                raise ValidationError(
                    'An approved campaign needs its campaign reference.')

    def _check_projection_write(self, vals):
        """Refuse a change to the campaign fields of a projected number
        that does not come from the projection."""
        if projection_allowed(self.env):
            return
        changed = [name for name in PROJECTED_CAMPAIGN_FIELDS if name in vals]
        if changed and (self.filtered('campaign_projected') or vals.get('campaign_projected')):
            raise UserError(
                'The campaign of a projected number is edited on the texting campaign (%s).'
                % ', '.join(changed))

    @api.model_create_multi
    def create(self, vals_list):
        defaults = self.default_get(list(TEXTABLE_POLICY_FIELDS))
        for vals in vals_list:
            self._check_projection_write(vals)
            self._textable_check_policy_change(vals, lambda name: [defaults.get(name)])
            if 'phone_number' in vals:
                vals['phone_number'] = normalize_phone(vals['phone_number'])
        records = super().create(vals_list)
        self.env['connect.settings']._textable_sync_configure_menu()
        return records

    def write(self, vals):
        self._check_projection_write(vals)
        self._textable_check_policy_change(vals, lambda name: self.mapped(name))
        if 'phone_number' in vals:
            vals['phone_number'] = normalize_phone(vals['phone_number'])
        result = super().write(vals)
        if {'active', 'campaign_state', 'textable_user_id'} & set(vals):
            self.env['connect.settings']._textable_sync_configure_menu()
        return result

    def unlink(self):
        result = super().unlink()
        self.env['connect.settings']._textable_sync_configure_menu()
        return result

    def _authorize_credentials(self):
        """Check the real uid even on a sudo record, before reading credentials."""
        self.ensure_one()
        user = self.env.user.with_user(self.env.uid)
        number = self.sudo()
        if (not user.active or user.share or user._is_public()
                or number.company_id not in user.company_ids):
            raise AccessError('Textable actor or company is not authorized.')
        if not user.has_group('base.group_system'):
            assigned = self.env['connect.user'].sudo().search([('user', '=', user.id)], limit=1)
            if (not user.has_group('connect.group_user') or not assigned
                    or assigned not in number.user_ids or assigned.message_provider != 'textable'):
                raise AccessError('Textable sender is not assigned to this actor.')

    def _textable_client(self):
        self._authorize_credentials()
        number = self.sudo()
        if not number.active:
            raise UserError('Textable sender is archived.')
        try:
            params = self.env['ir.config_parameter'].sudo()
            uid = credential(params.get_param(number._credential_parameter_key('account_uid')))
            key = credential(params.get_param(number._credential_parameter_key('api_key')))
            return TextableClient(self.env['connect.settings']._textable_base_url(), uid, key)
        except Exception:
            raise UserError('Textable credentials unavailable.') from None

    def action_textable_test_connection(self):
        """One read-only GET with this number's token. Reports the status
        only."""
        self.ensure_one()
        if not self.env.user.with_user(self.env.uid).has_group('base.group_system'):
            raise AccessError('Only system administrators can test the Textable connection.')
        result = self._textable_client().probe()
        _logger.info(
            'Textable connection test for number %s (%s): %s',
            self.id, last4(self.phone_number), result.detail)
        ok = result.outcome == 'accepted'
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': 'Textable connection',
                'message': '%s: %s (%s)' % (
                    self.name, 'token accepted' if ok else result.outcome,
                    result.detail),
                'type': 'success' if ok else 'danger',
                'sticky': not ok,
            },
        }

    def action_textable_rotate_relay(self):
        """Issue a new relay URL for the Textable user of this number and
        show it once. It serves every number that user holds."""
        self.ensure_one()
        if not self.env.is_system():
            raise AccessError('Only system administrators can rotate a Textable relay secret.')
        url = self.env['connect.textable.relay']._textable_rotate(self.textable_user_id)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': 'Textable relay URL',
                'message': (
                    'Register this URL as the Relay Webhook of Textable user %s. '
                    'It serves every number that user holds, it is shown once, '
                    'and Odoo keeps only its hash. %s' % (self.textable_user_id, url)),
                'sticky': True,
                'type': 'warning',
            },
        }

    def action_textable_open_test_message(self):
        self.ensure_one()
        if not self.env.is_system():
            raise AccessError('Only system administrators can send a Textable test message.')
        return {
            'type': 'ir.actions.act_window',
            'name': 'Send Textable Test Message',
            'res_model': 'connect.textable.test.message',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_number_id': self.id},
        }

    def action_textable_onboarding(self):
        self.ensure_one()
        Wizard = self.env['connect.textable.onboarding']
        actor = Wizard._actor()
        number = self.with_user(actor)
        number.check_access('read')
        if number.company_id not in actor.company_ids or number.company_id not in number.env.companies:
            raise AccessError('The sender company is not available to this actor.')
        wizard = Wizard.with_user(actor).create({
            'company_id': number.company_id.id,
            'intended_account': number.textable_user_id,
            'number_id': number.id,
        })
        return wizard._open()
