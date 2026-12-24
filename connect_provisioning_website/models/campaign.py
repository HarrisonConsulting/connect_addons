from odoo import _, api, models
from odoo.exceptions import AccessError, UserError
from odoo.tools.misc import str2bool


class ProvisioningCampaign(models.Model):
    _inherit = 'connect.provisioning.campaign'

    def _compute_optin_url(self):
        for campaign in self:
            base = (campaign.company_id.website_id.sudo().get_base_url() or '').rstrip('/')
            campaign.optin_url = '%s/sms-opt-in/%d' % (base, campaign.id) if campaign.id and base else ''

    @api.model
    def _captcha_ready(self):
        """Whether reCAPTCHA is enabled and has its secret key, the same test
        ``ir.http`` applies before it lets a request through unchecked."""
        params = self.env['ir.config_parameter'].sudo()
        return bool(str2bool(params.get_param('enable_recaptcha', default=True))
                    and params.get_param('recaptcha_private_key'))

    def _check_optin_publisher(self, vals, opening):
        if 'optin_published' in vals and not self.env.su and not self.env.user.has_group(
                'connect_provisioning.group_provisioning_manager'):
            raise AccessError(_('Only a provisioning manager can open or close the opt-in page.'))
        if opening and not self._captcha_ready():
            raise UserError(_(
                'Enable reCAPTCHA and set its secret key in the website settings before '
                'opening the opt-in page: without it anyone could sign up any phone number.'))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._check_optin_publisher(vals, bool(vals.get('optin_published')))
        return super().create(vals_list)

    def write(self, vals):
        self._check_optin_publisher(
            vals, bool(vals.get('optin_published')) and not all(self.mapped('optin_published')))
        return super().write(vals)
