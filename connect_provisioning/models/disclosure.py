import hashlib
import html
import re

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..compliance.engine import html_to_text
from ..disclosure_defaults import DEFAULT_BODIES

KINDS = [
    ('privacy_sms', 'Texting privacy clause'),
    ('sms_terms', 'Texting program terms'),
    ('optin', 'Opt-in disclosure'),
    ('call_terms', 'Calling and recording terms'),
]
# Set only when a version is published; a person's write never carries them.
SERVER_FIELDS = frozenset({'state', 'body_text', 'sha256', 'published_at'})
# A placeholder reaches the stored body as {name}, or as %7Bname%7D inside a link, which the sanitiser escapes.
PLACEHOLDER_RE = re.compile(r'(?:\{|%7B)([a-z_]+)(?:\}|%7D)', re.I)


def fill_placeholders(markup, values):
    """The markup with each known placeholder replaced by its escaped value; any other brace stays."""
    def replace(match):
        name = match.group(1).lower()
        return html.escape(str(values[name]), quote=True) if name in values else match.group(0)
    return PLACEHOLDER_RE.sub(replace, markup or '')


class ProvisioningDisclosure(models.Model):
    _name = 'connect.provisioning.disclosure'
    _description = 'Texting disclosure'
    _order = 'company_id, kind, version desc'

    _one_published = models.UniqueIndex(
        "(company_id, kind) WHERE state = 'published'",
        'A company has one published disclosure of each kind.')
    _version_unique = models.Constraint(
        'UNIQUE (company_id, kind, version)', 'This version of the disclosure already exists.')

    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company, index=True,
        help='The company whose public pages carry this text.')
    kind = fields.Selection(KINDS, required=True, help='Which public text this is.')
    version = fields.Integer(
        required=True, copy=False, default=lambda self: 0,
        help='The version number. A published version never changes; edits make the next version.')
    body = fields.Html(
        help='The text. Placeholders {brand} {program} {frequency} {support_phone} '
                             '{support_email} {website} {optin_url} {privacy_url} {terms_url} are filled when published.')
    body_text = fields.Text(readonly=True, copy=False, help='The plain text frozen at publication.')
    sha256 = fields.Char(readonly=True, copy=False, help='The SHA-256 of the frozen plain text, in hex.')
    state = fields.Selection(
        [('draft', 'Draft'), ('published', 'Published'), ('retired', 'Retired')],
        default='draft', required=True, copy=False, help='Only a published version is shown on public pages.')
    published_at = fields.Datetime(readonly=True, copy=False, help='When this version was published.')
    public_url = fields.Char(compute='_compute_public_url', help='Where this text is served, when a website module serves it.')

    @api.depends('kind', 'state')
    def _compute_public_url(self):
        for disclosure in self:
            disclosure.public_url = ''

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            vals_list = [{k: v for k, v in vals.items() if k not in SERVER_FIELDS} for vals in vals_list]
        for vals in vals_list:
            if not vals.get('version'):
                company = vals.get('company_id') or self.env.company.id
                latest = self.sudo().search([('company_id', '=', company), ('kind', '=', vals.get('kind'))],
                                            order='version desc', limit=1)
                vals['version'] = latest.version + 1
        return super().create(vals_list)

    def write(self, vals):
        if not self.env.su:
            if any(d.state != 'draft' for d in self):
                raise UserError(_('A published disclosure cannot change. Make a new version.'))
            if SERVER_FIELDS & set(vals):
                raise AccessError(_('Publish a draft with its Publish button.'))
        return super().write(vals)

    def unlink(self):
        if any(d.state != 'draft' for d in self):
            raise UserError(_('Only a draft disclosure can be deleted.'))
        return super().unlink()

    @api.model
    def _seed_defaults(self, companies=None):
        """A draft of the default text for every kind a company has no version of. Nothing is published."""
        Disclosure = self.sudo()
        companies = companies or self.env['res.company'].sudo().search([])
        vals_list = []
        for company in companies:
            held = set(Disclosure.search([('company_id', '=', company.id)]).mapped('kind'))
            vals_list += [{'company_id': company.id, 'kind': kind, 'body': body}
                          for kind, body in DEFAULT_BODIES.items() if kind not in held]
        return Disclosure.create(vals_list)

    def action_use_default(self):
        """Put the default text back into a draft."""
        for disclosure in self:
            if disclosure.state != 'draft':
                raise UserError(_('Only a draft can take the default text. Make a new version first.'))
            disclosure.body = DEFAULT_BODIES[disclosure.kind]

    def _render_values(self):
        """Placeholder values from the company's latest brand and campaign, else the company itself."""
        self.ensure_one()
        company = self.company_id
        brand = self.env['connect.provisioning.brand'].sudo().search(
            [('company_id', '=', company.id)], order='id desc', limit=1)
        campaign = self.env['connect.provisioning.campaign'].sudo().search(
            [('company_id', '=', company.id)], order='id desc', limit=1)
        return {
            'brand': brand.brand_name or company.name,
            'program': campaign.program_name or '',
            'frequency': campaign.frequency_text or '',
            'support_phone': brand.phone or company.phone or '',
            'support_email': brand.email or company.email or '',
            'website': brand.website or company.website or '',
            'optin_url': campaign.optin_url or '',
            'privacy_url': campaign.privacy_policy_url or '',
            'terms_url': campaign.terms_url or '',
        }

    def action_publish(self):
        if not self.env.su and not self.env.user.has_group('connect_provisioning.group_provisioning_manager'):
            raise AccessError(_('Only a provisioning manager can publish a disclosure.'))
        for disclosure in self:
            if disclosure.state != 'draft':
                raise UserError(_('Only a draft can be published.'))
            if not html_to_text(disclosure.body):
                raise UserError(_('The disclosure has no text.'))
            previous = self.sudo().search([
                ('company_id', '=', disclosure.company_id.id), ('kind', '=', disclosure.kind),
                ('state', '=', 'published')])
            previous.write({'state': 'retired'})
            self.env.flush_all()
            rendered = fill_placeholders(disclosure.body, disclosure._render_values())
            text = html_to_text(rendered)
            disclosure.sudo().write({
                'body': Markup(rendered), 'body_text': text,
                'sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(),
                'state': 'published', 'published_at': fields.Datetime.now(),
            })

    def action_new_version(self):
        """A draft copy of this version, ready to edit."""
        self.ensure_one()
        draft = self.copy({'body': self.body, 'version': 0})
        return {
            'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': draft.id,
            'view_mode': 'form', 'target': 'current',
        }
