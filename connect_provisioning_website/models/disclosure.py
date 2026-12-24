from odoo import api, models

# The public route of each disclosure kind that has a page of its own.
ROUTES = {
    'privacy_sms': '/sms-privacy',
    'call_terms': '/call-terms',
    'sms_terms': '/sms-terms',
}


class ProvisioningDisclosure(models.Model):
    _inherit = 'connect.provisioning.disclosure'

    @api.depends('kind', 'state', 'company_id')
    def _compute_public_url(self):
        for disclosure in self:
            route = ROUTES.get(disclosure.kind)
            if route and disclosure.state == 'published':
                base = (disclosure.company_id.website_id.sudo().get_base_url() or '').rstrip('/')
                disclosure.public_url = base + route
            else:
                disclosure.public_url = ''

    @api.model
    def _published_for(self, kind, company):
        """The published disclosure of a kind for a company, read as the server."""
        return self.sudo().search([
            ('company_id', '=', company.id), ('kind', '=', kind), ('state', '=', 'published')], limit=1)
