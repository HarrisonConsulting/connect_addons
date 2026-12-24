from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    connect_provisioning_currency_id = fields.Many2one(
        related='company_id.currency_id', string='Company currency',
        help='The currency of the monthly cap. Priced requests are accepted only in US dollars.')
    connect_provisioning_monthly_cap = fields.Monetary(
        related='company_id.connect_provisioning_monthly_cap', readonly=False,
        currency_field='connect_provisioning_currency_id',
        help='The most this company lets numbers and texting registration spend in a calendar month. '
             'Empty or zero refuses every priced request.')
    connect_sms_privacy_url = fields.Char(
        related='company_id.connect_sms_privacy_url', readonly=False,
        help='The privacy page the texting campaigns cite. When empty, the published texting privacy '
             'disclosure of this company is used.')
    connect_sms_terms_url = fields.Char(
        related='company_id.connect_sms_terms_url', readonly=False,
        help='Your own texting terms page. Empty uses the published texting program terms.')
    connect_call_terms_url = fields.Char(
        related='company_id.connect_call_terms_url', readonly=False,
        help='Your own calling and recording terms page. Empty uses the published calling terms.')
