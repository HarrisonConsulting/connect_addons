import re

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

# Values of the registry's industry vertical, as published in the Telnyx brand registration reference.
VERTICALS = [
    ('PROFESSIONAL', 'Professional services'), ('REAL_ESTATE', 'Real estate'),
    ('HEALTHCARE', 'Healthcare'), ('HUMAN_RESOURCES', 'Human resources'),
    ('ENERGY', 'Energy'), ('ENTERTAINMENT', 'Entertainment'), ('RETAIL', 'Retail'),
    ('TRANSPORTATION', 'Transportation'), ('AGRICULTURE', 'Agriculture'),
    ('INSURANCE', 'Insurance'), ('POSTAL', 'Postal'), ('EDUCATION', 'Education'),
    ('HOSPITALITY', 'Hospitality'), ('FINANCIAL', 'Financial'), ('POLITICAL', 'Political'),
    ('GAMBLING', 'Gambling'), ('LEGAL', 'Legal'), ('CONSTRUCTION', 'Construction'),
    ('NGO', 'NGO'), ('MANUFACTURING', 'Manufacturing'), ('GOVERNMENT', 'Government'),
    ('TECHNOLOGY', 'Technology'), ('COMMUNICATION', 'Communication'),
]
ENTITY_TYPES = [
    ('PRIVATE_PROFIT', 'Private company'), ('PUBLIC_PROFIT', 'Public company'),
    ('NON_PROFIT', 'Non-profit'), ('GOVERNMENT', 'Government'),
    ('SOLE_PROPRIETOR', 'Sole proprietor'),
]
BRAND_STATES = [
    ('draft', 'Draft'), ('submitted', 'Submitted'), ('verified', 'Verified'),
    ('vetted_verified', 'Vetted and verified'), ('unverified', 'Unverified'),
    ('rejected', 'Rejected'), ('deleted', 'Deleted'),
]
# Written only by the server's own steps: the poll, a result and a portal result a manager records.
REGISTRY_FIELDS = frozenset({'registry_brand_id', 'registry_state', 'registry_detail', 'last_polled_at'})
# Fields that, once changed, send reviewed requests back to draft.
INPUT_FIELDS = frozenset({
    'entity_type', 'brand_name', 'company_name', 'ein', 'alt_business_id', 'alt_business_id_type',
    'phone', 'street', 'city', 'state', 'postal_code', 'country', 'email', 'website', 'vertical',
    'stock_symbol', 'stock_exchange', 'attest_legal_name', 'attest_actual_sender',
    'registration_route', 'attest_csp_of_record',
})


def normalise_ein(vat):
    """12-3456789 from 12-3456789 or 123456789; empty when vat is not an EIN."""
    match = re.match(r'^(\d{2})-?(\d{7})$', (vat or '').strip())
    return '%s-%s' % match.groups() if match else ''


def normalise_phone(phone):
    """+1XXXXXXXXXX from an 11 digit number starting with 1 or a 10 digit number; else empty."""
    digits = re.sub(r'\D', '', phone or '')
    if len(digits) == 11 and digits.startswith('1'):
        return '+' + digits
    if len(digits) == 10:
        return '+1' + digits
    return ''


def phone_npa(phone):
    """The three digit area code of a North American number, or empty."""
    normal = normalise_phone(phone)
    return normal[2:5] if normal else ''


def normalise_website(website):
    website = (website or '').strip()
    if website and '://' not in website:
        website = 'https://' + website
    return website


class ProvisioningBrand(models.Model):
    _name = 'connect.provisioning.brand'
    _description = 'Texting brand'
    _inherit = ['mail.thread']
    _rec_name = 'brand_name'
    _order = 'brand_name, id'

    _ein_unique = models.UniqueIndex(
        "(ein) WHERE ein IS NOT NULL AND ein <> ''", 'Another brand already has this EIN.')

    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company, index=True,
        help='The company this brand registers for.')
    entity_type = fields.Selection(
        ENTITY_TYPES, required=True, default='PRIVATE_PROFIT', tracking=True,
        help='The registry type of the business. A sole proprietor has no EIN.')
    brand_name = fields.Char(
        string='Display name', required=True, tracking=True,
        help='The name customers know, sent as the registry display name. Every sample message must carry it.')
    company_name = fields.Char(
        string='Legal company name', required=True, help='The legal name on the EIN record.')
    ein = fields.Char(
        string='EIN', copy=False, help='The federal tax ID, formatted 12-3456789. Empty for a sole proprietor.')
    alt_business_id = fields.Char(
        string='Alternative business ID', help='A DUNS, GIIN or LEI number, when the brand has one.')
    alt_business_id_type = fields.Selection(
        [('DUNS', 'DUNS'), ('GIIN', 'GIIN'), ('LEI', 'LEI')], string='Alternative ID type',
        help='The kind of alternative business ID.')
    phone = fields.Char(help='The brand phone in E.164 form, +1 then ten digits.')
    street = fields.Char(help='The brand street address.')
    city = fields.Char(help='The brand city.')
    state = fields.Char(help='The two letter state or province code.')
    postal_code = fields.Char(help='The brand postal code.')
    country = fields.Char(default='US', help='The two letter country code, US or CA.')
    email = fields.Char(help='The brand contact email. Its domain should match the website.')
    website = fields.Char(help='The brand website. It must answer over https and show the company name.')
    vertical = fields.Selection(VERTICALS, help='The registry industry of the brand.')
    stock_symbol = fields.Char(help='The stock ticker, required for a public company.')
    stock_exchange = fields.Char(help='The stock exchange, such as NYSE or NASDAQ.')
    attest_legal_name = fields.Boolean(
        string='The legal name matches the EIN record',
        help='The person registering confirms the legal name is the one on the EIN record.')
    attest_actual_sender = fields.Boolean(
        string='This company is the sender',
        help='The person registering confirms the brand is the sender of the texts, '
             'not a software vendor or reseller.')
    registration_route = fields.Selection(
        [('voicetel_csp', 'VoiceTel as CSP of record'), ('provider_portal', 'Provider of record portal')],
        required=True, default='provider_portal',
        help='Where the registration is made: through VoiceTel under this company\'s own contract, '
             'or in the portal of the provider of record.')
    attest_csp_of_record = fields.Boolean(
        string='VoiceTel is the CSP of record',
        help='VoiceTel is the CSP of record for this brand under the company\'s own contract.')
    registry_brand_id = fields.Char(copy=False, tracking=True, help='The brand ID the registry returned.')
    registry_state = fields.Selection(
        BRAND_STATES, default='draft', required=True, copy=False, tracking=True,
        help='Where the registry has this brand. Written by the poll, or by a person from the portal result.')
    registry_detail = fields.Char(copy=False, help='What the registry last said, in one sentence.')
    last_polled_at = fields.Datetime(copy=False, help='When the registry state was last read.')
    campaign_ids = fields.One2many(
        'connect.provisioning.campaign', 'brand_id', string='Campaigns', help='The texting campaigns of this brand.')
    finding_count = fields.Integer(compute='_compute_finding_count', help='Open findings on this brand.')

    @api.model
    def _prefill_from_company(self, company):
        route = 'provider_portal'
        try:
            adapter = self.env['connect.provisioning.request']._adapter('voicetel')
            if adapter.capabilities(company.id).get('ready'):
                route = 'voicetel_csp'
        except UserError:
            pass
        return {
            'company_id': company.id,
            'brand_name': company.name,
            'company_name': company.name,
            'ein': normalise_ein(company.vat),
            'phone': normalise_phone(company.phone),
            'street': company.street or '',
            'city': company.city or '',
            'state': company.state_id.code or '',
            'postal_code': company.zip or '',
            'country': company.country_id.code or 'US',
            'email': company.email or '',
            'website': normalise_website(company.website),
            'entity_type': 'PRIVATE_PROFIT',
            'registration_route': route,
        }

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        company = self.env['res.company'].browse(values.get('company_id') or self.env.company.id)
        for name, value in self._prefill_from_company(company).items():
            if name in fields_list and value:
                values[name] = value
        return values

    def _compute_finding_count(self):
        Finding = self.env['connect.provisioning.finding']
        for brand in self:
            brand.finding_count = Finding.search_count([
                ('res_model', '=', self._name), ('res_id', '=', brand.id), ('state', '=', 'open')])

    def _ein_clash_count(self):
        self.ensure_one()
        return self.sudo().search_count([('ein', '=', self.ein), ('id', '!=', self.id)])

    def _campaign_count(self):
        self.ensure_one()
        return len(self.campaign_ids)

    def _number_count(self):
        self.ensure_one()
        return len({e for campaign in self.campaign_ids for e in campaign._attached_e164s()})

    def _registry_payload(self):
        """The registry brand body, with the registry's own field names."""
        self.ensure_one()
        body = {
            'entityType': self.entity_type, 'displayName': self.brand_name,
            'companyName': self.company_name, 'ein': self.ein, 'phone': self.phone,
            'street': self.street, 'city': self.city, 'state': self.state,
            'postalCode': self.postal_code, 'country': self.country, 'email': self.email,
            'website': self.website, 'vertical': self.vertical,
            'stockSymbol': self.stock_symbol, 'stockExchange': self.stock_exchange,
            'altBusinessId': self.alt_business_id, 'altBusinessIdType': self.alt_business_id_type,
        }
        return {key: value for key, value in body.items() if value}

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            vals_list = [{k: v for k, v in vals.items() if k not in REGISTRY_FIELDS} for vals in vals_list]
        return super().create(vals_list)

    def write(self, vals):
        if not self.env.su and REGISTRY_FIELDS & set(vals):
            raise AccessError(_('The registry answer is recorded by the poll or from the portal result, not typed in.'))
        result = super().write(vals)
        if INPUT_FIELDS & set(vals):
            self.env['connect.provisioning.request']._return_open_to_draft(
                [('brand_id', 'in', self.ids)], _('The brand changed after review.'))
        return result

    def action_check(self):
        from ..compliance import engine
        engine.evaluate(self)
        return self.action_open_findings()

    def action_open_findings(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Findings'),
            'res_model': 'connect.provisioning.finding',
            'view_mode': 'list,form',
            'domain': [('res_model', '=', self._name), ('res_id', '=', self.id)],
        }
