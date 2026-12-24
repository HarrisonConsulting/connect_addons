import re

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..compliance import rules
from .campaign_template import USE_CASES

CAMPAIGN_STATES = [
    ('draft', 'Draft'), ('packet_sent', 'Packet sent'), ('submitted', 'Submitted'),
    ('in_review', 'In review'), ('approved', 'Approved'), ('rejected', 'Rejected'),
    ('suspended', 'Suspended'), ('expired', 'Expired'), ('deactivated', 'Deactivated'),
]
# Written only by the server's own steps: the poll, a result and a portal result a manager records.
REGISTRY_FIELDS = frozenset({
    'registry_campaign_id', 'registry_state', 'registry_detail', 'decline_count', 'decline_reasons'})
# A change to any of these sends reviewed requests back to draft.
INPUT_FIELDS = frozenset({
    'brand_id', 'carrier', 'use_case', 'sub_use_cases', 'program_name', 'frequency_text',
    'description', 'message_flow', 'sample_1', 'sample_2', 'sample_3', 'sample_4', 'sample_5',
    'help_message', 'optout_message', 'optin_message', 'optin_keywords', 'optout_keywords',
    'help_keywords', 'subscriber_optin', 'subscriber_optout', 'subscriber_help', 'number_pool',
    'age_gated', 'direct_lending', 'affiliate_marketing', 'optin_published',
})
# The registry's reseller id for a campaign no reseller sells: the brand attests it sends for itself.
NO_RESELLER = 'R000000'
# A change to any of these is projected onto the numbers of an approved campaign.
PROJECTED_FIELDS = frozenset({
    'registry_state', 'help_message', 'optout_message', 'use_case', 'sub_use_cases', 'registry_campaign_id'})


class ProvisioningCampaign(models.Model):
    _name = 'connect.provisioning.campaign'
    _description = 'Texting campaign'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _rec_name = 'program_name'
    _order = 'id desc'

    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company, index=True,
        help='The company this campaign registers for.')
    brand_id = fields.Many2one(
        'connect.provisioning.brand', required=True, ondelete='restrict', index=True, tracking=True,
        domain="[('company_id', '=', company_id)]", help='The brand that sends under this campaign.')
    carrier = fields.Selection(
        [('voicetel', 'VoiceTel'), ('apidaze', 'APIdaze'), ('textable', 'Textable (provider of record)')],
        required=True, default='textable',
        help='Whose registry connection files this campaign. Textable means the provider of record\'s portal.')
    template_id = fields.Many2one(
        'connect.provisioning.campaign.template', help='The template the texts started from.')
    use_case = fields.Selection(
        USE_CASES, required=True, default='CUSTOMER_CARE', tracking=True,
        help='The registry use case. After registration a change means a new campaign.')
    sub_use_cases = fields.Char(help='For a mixed campaign, 2 to 5 sub use cases separated by commas.')
    program_name = fields.Char(required=True, help='The name of the texting program, as customers see it.')
    frequency_text = fields.Char(
        help='The message frequency sentence, for example "Message frequency varies".')
    description = fields.Text(help='What the campaign does, in 2 to 4 sentences that name the brand.')
    message_flow = fields.Text(help='How people opt in, naming each method and the opt-in page address.')
    sample_1 = fields.Text(help='A sample message that names the brand.')
    sample_2 = fields.Text(help='A second sample message.')
    sample_3 = fields.Text(help='A third sample message.')
    sample_4 = fields.Text(help='A fourth sample message.')
    sample_5 = fields.Text(help='A fifth sample message.')
    help_message = fields.Text(help='The reply to HELP. It names the brand and gives a way to reach customer care.')
    optout_message = fields.Text(help='The reply to STOP. It names the brand and says no more messages will be sent.')
    optin_message = fields.Text(help='The confirmation sent after someone opts in.')
    optin_keywords = fields.Char(default='START,YES', help='Words that opt a person in, separated by commas.')
    optout_keywords = fields.Char(
        default='STOP,END,UNSUBSCRIBE,CANCEL,QUIT', help='Words that opt a person out, separated by commas.')
    help_keywords = fields.Char(default='HELP', help='Words that ask for help, separated by commas.')
    subscriber_optin = fields.Boolean(default=True, help='Subscribers can opt in.')
    subscriber_optout = fields.Boolean(default=True, help='Subscribers can opt out.')
    subscriber_help = fields.Boolean(default=True, help='Subscribers can ask for help.')
    embedded_link = fields.Boolean(
        compute='_compute_embedded', store=True, help='A sample message carries a link. Computed from the samples.')
    embedded_phone = fields.Boolean(
        compute='_compute_embedded', store=True, help='A sample message carries a phone number. Computed from the samples.')
    number_pool = fields.Boolean(help='The campaign uses more than 49 numbers.')
    age_gated = fields.Boolean(help='Messages go only to people old enough for the product they describe.')
    direct_lending = fields.Boolean(help='The campaign talks about loans or credit.')
    affiliate_marketing = fields.Boolean(help='The campaign sends affiliate marketing, which carriers refuse.')
    privacy_policy_url = fields.Char(
        compute='_compute_urls', help='The privacy page: the company setting, else the published texting privacy disclosure.')
    terms_url = fields.Char(compute='_compute_urls', help='The terms page: the company setting, else the published texting program terms.')
    optin_url = fields.Char(compute='_compute_optin_url', help='The address of this campaign\'s opt-in page.')
    optin_published = fields.Boolean(
        string='Opt-in page open', help='The opt-in page takes sign-ups for this campaign.')
    registry_campaign_id = fields.Char(copy=False, tracking=True, help='The campaign ID the registry returned.')
    registry_state = fields.Selection(
        CAMPAIGN_STATES, default='draft', required=True, copy=False, tracking=True,
        help='Where the registry has this campaign. Written by the poll, or by a person from the portal result.')
    registry_detail = fields.Char(copy=False, help='What the registry last said, in one sentence.')
    decline_count = fields.Integer(copy=False, help='How many times the registry declined this campaign.')
    decline_reasons = fields.Text(copy=False, help='One line for each decline.')
    number_e164s = fields.Char(compute='_compute_number_e164s', help='The numbers attached to this campaign.')
    finding_count = fields.Integer(compute='_compute_finding_count', help='Open findings on this campaign.')

    @api.depends('sample_1', 'sample_2', 'sample_3', 'sample_4', 'sample_5')
    def _compute_embedded(self):
        for campaign in self:
            text = '\n'.join(rules._samples(campaign))
            campaign.embedded_link = bool(rules.URL_RE.search(text))
            campaign.embedded_phone = bool(rules.PHONE_IN_TEXT_RE.search(text))

    @api.depends('company_id.connect_sms_privacy_url', 'company_id.connect_sms_terms_url')
    def _compute_urls(self):
        Disclosure = self.env['connect.provisioning.disclosure'].sudo()
        for campaign in self:
            def published(kind):
                return Disclosure.search([
                    ('company_id', '=', campaign.company_id.id), ('kind', '=', kind),
                    ('state', '=', 'published')], limit=1).public_url or ''
            campaign.privacy_policy_url = campaign.company_id.connect_sms_privacy_url or published('privacy_sms')
            campaign.terms_url = campaign.company_id.connect_sms_terms_url or published('sms_terms')

    def _compute_optin_url(self):
        base = (self.env['ir.config_parameter'].sudo().get_param('web.base.url') or '').rstrip('/')
        for campaign in self:
            campaign.optin_url = '%s/sms-opt-in/%d' % (base, campaign.id) if campaign.id and base else ''

    def _compute_number_e164s(self):
        for campaign in self:
            campaign.number_e164s = ', '.join(campaign._attached_e164s()) if campaign.id else ''

    def _compute_finding_count(self):
        Finding = self.env['connect.provisioning.finding']
        for campaign in self:
            campaign.finding_count = Finding.search_count([
                ('res_model', '=', self._name), ('res_id', '=', campaign.id), ('state', '=', 'open')])

    # ------------------------------------------------------------------
    # facts the rules read
    # ------------------------------------------------------------------

    def _send_use_case(self):
        """transactional, marketing or mixed: how the numbers' sending policy sees this campaign."""
        self.ensure_one()
        if self.use_case == 'MARKETING':
            return 'marketing'
        if self.use_case == 'MIXED' and 'MARKETING' in rules._sub_use_cases(self):
            return 'mixed'
        return 'transactional'

    def _attached_e164s(self, carrier=None):
        """Numbers whose attach step is done (or whose provider packet is done) and not detached since.

        With a carrier, only the numbers that carrier's steps attached.
        """
        self.ensure_one()
        if not self.id:
            return []
        domain = [
            ('campaign_id', '=', self.id), ('state', '=', 'done'), ('e164', '!=', False),
            ('action', 'in', ('attach', 'detach', 'packet'))]
        if carrier:
            domain.append(('carrier', '=', carrier))
        done = self.env['connect.provisioning.request'].sudo().search(domain, order='done_at, id')
        attached = []
        for request in done:
            if request.action == 'detach':
                attached = [e for e in attached if e != request.e164]
            elif request.action == 'attach' or (
                    request.action == 'packet' and (request.payload_frozen or {}).get('kind') == 'number'
                    and request.carrier == 'textable'):
                if request.e164 not in attached:
                    attached.append(request.e164)
        return attached

    def _duplicate_count(self):
        self.ensure_one()
        return self.sudo().search_count([
            ('brand_id', '=', self.brand_id.id), ('use_case', '=', self.use_case),
            ('description', '=', self.description), ('id', '!=', self.id),
            ('registry_state', 'not in', ('rejected', 'deactivated', 'expired'))])

    def _brand_in_plan(self):
        """A brand registration is open or done, so verification is on its way."""
        self.ensure_one()
        return bool(self.env['connect.provisioning.request'].sudo().search_count([
            ('brand_id', '=', self.brand_id.id), ('action', 'in', ('brand_submit', 'brand_register', 'packet')),
            ('state', 'not in', ('cancelled', 'failed'))]))

    # ------------------------------------------------------------------
    # registry payload and templates
    # ------------------------------------------------------------------

    def _registry_payload(self):
        """The registry campaign body, with the registry's own field names."""
        self.ensure_one()
        samples = {'sample%d' % i: getattr(self, 'sample_%d' % i) for i in range(1, 6)}
        body = {
            'brandId': self.brand_id.registry_brand_id,
            'usecase': self.use_case,
            'subUsecases': rules._sub_use_cases(self) or None,
            'resellerId': NO_RESELLER,
            'description': self.description,
            'messageFlow': self.message_flow,
            'helpMessage': self.help_message,
            'optinMessage': self.optin_message,
            'optoutMessage': self.optout_message,
            'optinKeywords': self.optin_keywords,
            'optoutKeywords': self.optout_keywords,
            'helpKeywords': self.help_keywords,
            'subscriberOptin': self.subscriber_optin,
            'subscriberOptout': self.subscriber_optout,
            'subscriberHelp': self.subscriber_help,
            'embeddedLink': self.embedded_link,
            'embeddedPhone': self.embedded_phone,
            'numberPool': self.number_pool,
            'ageGated': self.age_gated,
            'directLending': self.direct_lending,
            'affiliateMarketing': self.affiliate_marketing,
            'privacyPolicyLink': self.privacy_policy_url,
            'termsAndConditionsLink': self.terms_url,
            'optinUrl': self.optin_url,
        }
        body.update(samples)
        return {key: value for key, value in body.items() if value not in (None, '', False) or isinstance(value, bool)}

    def _template_values(self):
        self.ensure_one()
        brand = self.brand_id
        return {
            'brand': brand.brand_name, 'program': self.program_name or brand.brand_name,
            'frequency': self.frequency_text or '', 'support_phone': brand.phone,
            'support_email': brand.email, 'website': brand.website,
            'optin_url': self.optin_url, 'privacy_url': self.privacy_policy_url,
            'terms_url': self.terms_url,
        }

    def _apply_template(self, template):
        """Fill the texts from a template, with the frequency kept when already chosen."""
        for campaign in self:
            if not campaign.program_name:
                campaign.program_name = campaign.brand_id.brand_name
            values = template._render(dict(campaign._template_values(), frequency=campaign.frequency_text or template.frequency_text))
            if campaign.frequency_text:
                values.pop('frequency_text')
            values['template_id'] = template.id
            campaign.write(values)

    # ------------------------------------------------------------------
    # writes and projection
    # ------------------------------------------------------------------

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            vals_list = [{k: v for k, v in vals.items() if k not in REGISTRY_FIELDS} for vals in vals_list]
        return super().create(vals_list)

    def write(self, vals):
        if not self.env.su and REGISTRY_FIELDS & set(vals):
            raise AccessError(_('The registry answer is recorded by the poll or from the portal result, not typed in.'))
        if 'use_case' in vals:
            for campaign in self:
                if campaign.registry_campaign_id and vals['use_case'] != campaign.use_case:
                    raise UserError(_('A registered campaign keeps its use case. Make a new campaign.'))
        result = super().write(vals)
        if INPUT_FIELDS & set(vals):
            self.env['connect.provisioning.request']._return_open_to_draft(
                [('campaign_id', 'in', self.ids)], _('The campaign changed after review.'))
        if PROJECTED_FIELDS & set(vals):
            self._project_to_textable()
        return result

    def _project_to_textable(self, detached=()):
        """Copy the HELP and STOP texts and the campaign state onto each Textable number."""
        Request = self.env['connect.provisioning.request']
        try:
            adapter = Request._adapter('textable')
        except UserError:
            return
        for campaign in self:
            approved = campaign.registry_state == 'approved'
            values = {
                'campaign_state': 'approved' if approved else 'not_approved',
                'campaign_reference': campaign.registry_campaign_id or '',
                'campaign_use_case': campaign._send_use_case(),
                'help_reply': campaign.help_message if approved else '',
                'stop_confirmation': campaign.optout_message if approved else '',
            }
            cleared = dict(values, campaign_state='not_approved', help_reply='', stop_confirmation='')
            for e164, body in (
                    [(e164, values) for e164 in campaign._attached_e164s('textable')]
                    + [(e164, cleared) for e164 in detached]):
                answer = adapter.project_campaign(campaign.company_id.id, e164, body)
                if isinstance(answer, dict) and not answer.get('ok', True):
                    campaign._projection_failed(e164, answer.get('detail') or '')

    def _projection_failed(self, e164, detail):
        """Tell the managers that a number did not take the campaign's state."""
        self.ensure_one()
        summary = _('The texting setup of %s was not updated', e164)
        group = self.env.ref('connect_provisioning.group_provisioning_manager')
        campaign = self.sudo()
        for manager in group.sudo().user_ids.filtered(lambda u: u.active and self.company_id in u.company_ids):
            if not campaign.activity_ids.filtered(lambda a: a.summary == summary and a.user_id == manager):
                campaign.activity_schedule(
                    'mail.mail_activity_data_todo', user_id=manager.id, summary=summary, note=detail)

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
