from odoo import api, fields, models

FOOTER_VIEW = 'connect_provisioning_website.footer_sms_links'


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    connect_sms_footer_links = fields.Boolean(
        string='Texting links in the footer', compute='_compute_connect_sms_footer_links',
        store=True, readonly=False,
        help='Show links to the texting terms and the texting privacy page in the footer of this website.')
    connect_provisioning_trusted_proxy_header = fields.Char(
        string='Visitor address header', config_parameter='connect_provisioning_website.trusted_proxy_header',
        groups='base.group_system',
        help='The request header that carries the visitor address when a proxy in front of Odoo sets it, '
             'for example CF-Connecting-IP. It is believed only when the request comes from one of the '
             'proxy networks below. Leave empty to record the address Odoo sees.')
    connect_provisioning_trusted_proxy_networks = fields.Char(
        string='Proxy networks', config_parameter='connect_provisioning_website.trusted_proxy_networks',
        groups='base.group_system',
        help='Comma-separated networks of the proxies in front of Odoo, for example 173.245.48.0/20, '
             '10.0.0.0/8. The visitor address header is read only when the request arrives from one '
             'of them; a request from anywhere else records the address Odoo sees.')

    @api.depends('website_id')
    def _compute_connect_sms_footer_links(self):
        for settings in self:
            website = settings.with_context(website_id=settings.website_id.id).website_id
            settings.connect_sms_footer_links = bool(website.is_view_active(FOOTER_VIEW))

    def set_values(self):
        super().set_values()
        if self.website_id:
            website = self.with_context(website_id=self.website_id.id).website_id
            footer = website.viewref(FOOTER_VIEW)
            if footer.active != self.connect_sms_footer_links:
                footer.active = self.connect_sms_footer_links
