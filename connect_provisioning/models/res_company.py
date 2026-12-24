from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

OWN_PAGE_FIELDS = ('connect_sms_terms_url', 'connect_sms_privacy_url', 'connect_call_terms_url')


class ResCompany(models.Model):
    _inherit = 'res.company'

    connect_provisioning_monthly_cap = fields.Monetary(
        string='Monthly numbers and texting cap', currency_field='currency_id',
        help='The most this company lets numbers and texting registration spend in a calendar month. '
             'Empty or zero refuses every priced request.')
    connect_sms_privacy_url = fields.Char(
        string='Texting privacy page',
        help='The privacy page the texting campaigns cite. When empty, the published texting privacy '
             'disclosure of this company is used.')
    connect_sms_terms_url = fields.Char(
        string='Texting terms page',
        help='Your own texting terms page. When empty, the published texting program terms of this '
             'company are used.')
    connect_call_terms_url = fields.Char(
        string='Calling terms page',
        help='Your own calling and recording terms page. When empty, the published calling terms of '
             'this company are used.')

    @api.constrains(*OWN_PAGE_FIELDS)
    def _check_connect_own_pages(self):
        for company in self:
            for name in OWN_PAGE_FIELDS:
                if company[name] and not company[name].startswith('https://'):
                    raise ValidationError(_('%s must start with https://.', self._fields[name].string))

    @api.model_create_multi
    def create(self, vals_list):
        companies = super().create(vals_list)
        self.env['connect.provisioning.disclosure']._seed_defaults(companies)
        return companies
