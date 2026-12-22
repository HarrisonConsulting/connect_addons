from odoo import fields, models

from ..tools.parameters import PROVIDER_NAME, PROVIDER_URL


class Provider(models.AbstractModel):
    """The provider named in Settings, for the setup screens to show beside their plain words."""
    _name = 'connect.apidaze.provider'
    _description = 'Phone service provider shown on the setup screens'

    provider_name = fields.Char(
        compute='_compute_provider', string='Your provider',
        help='The company that sells you this phone service, as entered in Settings. Empty when none is entered.')
    provider_url = fields.Char(
        compute='_compute_provider', string='Their website',
        help="Your provider's web address, as entered in Settings. Empty when none is entered.")

    def _compute_provider(self):
        parameters = self.env['ir.config_parameter'].sudo()
        name = (parameters.get_param(PROVIDER_NAME) or '').strip()
        url = (parameters.get_param(PROVIDER_URL) or '').strip() if name else ''
        for record in self:
            record.provider_name = name or False
            record.provider_url = url or False
