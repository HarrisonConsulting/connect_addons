# -*- coding: utf-8 -*-
from odoo import api, fields, models

# Where Settings keeps the account. get_param, so Vault can hold the keys. For the
# account SID and the VoiceML key the old column and connect.voicetel_* mirror
# stay as they are and are read only when there is no parameter here, so a row
# left from before can win; the status on Settings says which one is in use. The
# numbers and messaging key has only the parameter.
REST_KEY = 'voicetel_rest_api_key'
PARAMETERS = {
    'voicetel_account_sid': 'connect_voicetel.account_sid',
    'voicetel_api_key': 'connect_voicetel.api_key',
    REST_KEY: 'connect_voicetel.rest_api_key',
}


class VoiceTelCredentials(models.Model):
    _inherit = 'connect.settings'

    rest_provider = fields.Selection(
        selection_add=[('voicetel', 'VoiceTel')],
        ondelete={'voicetel': 'set null'},
    )

    @api.model
    def _get_client_credentials(self):
        """VoiceTel account SID and API key when VoiceTel is the selected provider."""
        if self.sudo().get_param('rest_provider') == 'voicetel':
            return (
                self.sudo().get_param('voicetel_account_sid'),
                self.sudo().get_param('voicetel_api_key'),
            )
        return super()._get_client_credentials()

    def _voicetel_may_read(self, field):
        if not field.groups or self.env.su:
            return True
        return any(
            self.env.user.has_group(group.strip())
            for group in field.groups.split(',')
            if group.strip() and not group.strip().startswith('!')
        )

    def _read_icp(self, param):
        key = PARAMETERS.get(param)
        if key and self._voicetel_may_read(self._fields[param]):
            value = self.env['ir.config_parameter'].sudo().get_param(key)
            if value:
                return value
        return super()._read_icp(param)

    @api.model
    def _voicetel_parameter_saved(self, param):
        """Whether a filled parameter row exists for PARAM. Never reads a value or calls Vault."""
        return bool(self.env['ir.config_parameter'].sudo().search_count(
            [('key', '=', PARAMETERS[param]), ('value', '!=', False)], limit=1))

    @api.model
    def _voicetel_credential_source(self, param):
        """Where a reader finds PARAM: 'parameter', 'both', 'legacy' or False.

        Asks only whether a filled row exists, so looking never reads a value
        or calls Vault. A key held in Vault with no row here answers False.
        """
        icp = self.env['ir.config_parameter'].sudo()
        parameter = self._voicetel_parameter_saved(param)
        legacy = bool(
            icp.search_count([('key', '=', self._icp_key(param)), ('value', '!=', False)], limit=1)
            or self.sudo().search_count([(param, '!=', False)], limit=1))
        if parameter:
            return 'both' if legacy else 'parameter'
        return 'legacy' if legacy else False
