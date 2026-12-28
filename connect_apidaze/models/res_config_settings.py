"""Write-only APIdaze credentials, and the provider's name, on the standard Settings screen.

The credentials have no config_parameter= field, because Settings would send the value to the
browser. Their inputs only carry what was typed as far as set_values. The provider's name and web
address are not secrets, so they are ordinary system parameters.
"""
import logging

from psycopg2 import errors

from odoo import api, fields, models
from odoo.addons.connect.tools.callback_url import callback_origin
from odoo.exceptions import UserError, ValidationError

from ..tools import words

_logger = logging.getLogger(__name__)

INPUTS = ('apidaze_api_key_input', 'apidaze_secret_input')
# The request is retried on these with the same row, so the inputs must survive.
RETRIED = (errors.SerializationFailure, errors.DeadlockDetected, errors.LockNotAvailable)


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    apidaze_config_id = fields.Many2one(
        'connect.apidaze.config', string='Application', ondelete='cascade',
        default=lambda self: self.env['connect.apidaze.config'].sudo().search(
            [('company_id', '=', self.env.company.id)], order='id', limit=1),
        help='The APIdaze application these credentials belong to.')
    apidaze_api_key_input = fields.Char(
        # res.config.settings is one model for every app, and "API key" is already taken.
        string='APIdaze API key', groups='base.group_system', copy=False, prefetch=False,
        help='Typed here and saved as a system parameter. It is never shown again. Leave empty to keep what is saved.')
    apidaze_secret_input = fields.Char(
        string='API secret', groups='base.group_system', copy=False, prefetch=False,
        help='Typed here and saved as a system parameter. It is never shown again. Leave empty to keep what is saved.')
    apidaze_api_key_set = fields.Boolean(
        string='API key saved', compute='_compute_apidaze_credentials_set',
        help='Whether an API key is saved for this application.')
    apidaze_secret_set = fields.Boolean(
        string='API secret saved', compute='_compute_apidaze_credentials_set',
        help='Whether an API secret is saved for this application.')

    apidaze_provider_name = fields.Char(
        string='Your provider', config_parameter='connect_apidaze.provider_name',
        help='The company that sells you this phone service. The setup screens name it beside their plain '
             'words. Leave empty and they say "your provider".')
    apidaze_provider_url = fields.Char(
        string='Their website', config_parameter='connect_apidaze.provider_url',
        help="Your provider's web address, shown as a link beside their name. Shown only when a name is entered.")

    apidaze_callback_url = fields.Char(
        string='Callback address', config_parameter='connect.callback_url.apidaze',
        help='The public https address the phone service reaches this database on for this line, such as '
             'https://voice.example.com. Leave empty to use the same address as your other phone services. '
             'Saving it moves nothing: open Set up calling and connect again to give it to the phone service.')

    apidaze_dial_enabled = fields.Boolean(
        related='apidaze_config_id.dial_enabled', string='Calling is on', readonly=True,
        help='Whether people can place calls on this plan.')
    @api.depends('apidaze_config_id')
    def _compute_apidaze_credentials_set(self):
        for rec in self:
            saved = rec.apidaze_config_id.sudo()._credentials_set() if rec.apidaze_config_id else set()
            rec.apidaze_api_key_set = 'api_key' in saved
            rec.apidaze_secret_set = 'secret' in saved

    @api.constrains('apidaze_callback_url')
    def _check_apidaze_callback_url(self):
        # Precedent: /mnt/19/enterprise/account_accountant/models/res_config_settings.py
        for rec in self:
            if rec.apidaze_callback_url and not callback_origin(rec.apidaze_callback_url):
                raise ValidationError(words.CALLBACK_ADDRESS_SHAPE)

    def _apidaze_inputs(self):
        self.ensure_one()
        return tuple((self[name] or '').strip() or None for name in INPUTS)

    def _check_apidaze_inputs(self):
        """Refuse while the inputs are still in the transaction that would store them."""
        for rec in self.sudo(False):
            api_key, secret = rec._apidaze_inputs()
            if api_key or secret:
                if not rec.apidaze_config_id:
                    raise UserError('Choose the APIdaze application these credentials belong to.')
                rec.apidaze_config_id._check_credential_change(api_key, secret)

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        if any(vals.get(name) for vals in vals_list for name in INPUTS):
            records._check_apidaze_inputs()
        return records

    def write(self, vals):
        result = super().write(vals)
        if any(vals.get(name) for name in INPUTS):
            self._check_apidaze_inputs()
        return result

    def set_values(self):
        super().set_values()
        for rec in self:
            api_key, secret = rec._apidaze_inputs()
            if api_key or secret:
                if not rec.apidaze_config_id:
                    raise UserError('Choose the APIdaze application these credentials belong to.')
                rec.apidaze_config_id._store_credentials(api_key, secret)
            if rec.apidaze_api_key_input or rec.apidaze_secret_input:
                rec.write(dict.fromkeys(INPUTS, False))

    def execute(self):
        # The web client stores the form and calls execute in two requests, so a
        # failure here would roll the blanking back and leave the typed values in a
        # committed row. Any settings module failing after that row was stored counts.
        typed = any(rec[name] for rec in self.sudo() for name in INPUTS)
        try:
            return super().execute()
        except RETRIED:
            raise
        except Exception:
            if typed:
                self._apidaze_scrub_inputs()
            raise

    def _apidaze_scrub_inputs(self):
        ids = self.ids
        self.env.cr.rollback()
        try:
            with self.env.registry.cursor() as cr:
                cr.execute('UPDATE res_config_settings SET apidaze_api_key_input = NULL, '
                           'apidaze_secret_input = NULL WHERE id = ANY(%s)', [ids])
        except Exception:
            _logger.warning('The settings form still holds typed APIdaze credentials until '
                            'its row expires.')

    def action_apidaze_check_account(self):
        self.ensure_one()
        if not self.apidaze_config_id:
            raise UserError('Choose the APIdaze application to check.')
        return self.apidaze_config_id.action_check_account()

    def action_apidaze_remove_credentials(self):
        self.ensure_one()
        if not self.apidaze_config_id:
            raise UserError('Choose the APIdaze application to remove credentials from.')
        self.apidaze_config_id._remove_credentials()
        self.write(dict.fromkeys(INPUTS, False))
        return {'type': 'ir.actions.client', 'tag': 'reload'}
