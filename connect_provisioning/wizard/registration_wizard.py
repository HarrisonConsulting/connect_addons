from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..compliance import engine
from ..compliance.rules import VERIFIED_STATES
from ..tools import timing

STEPS = [('1', 'Brand'), ('2', 'Use case'), ('3', 'Messages'), ('4', 'Pages'), ('5', 'Review and timing')]


class ProvisioningRegistrationWizard(models.TransientModel):
    _name = 'connect.provisioning.registration.wizard'
    _description = 'Register for texting'

    step = fields.Selection(STEPS, default='1', required=True, help='The step the wizard is on.')
    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company, help='The company that registers.')
    brand_id = fields.Many2one(
        'connect.provisioning.brand', required=True, default=lambda self: self._default_brand_id(),
        help='The brand being registered. It is saved as you go, so closing the wizard loses nothing.')
    campaign_id = fields.Many2one(
        'connect.provisioning.campaign', help='The campaign being registered. It is saved as you go.')
    template_id = fields.Many2one(
        'connect.provisioning.campaign.template', string='Use case', help='The use case template the texts start from.')
    template_note = fields.Char(related='template_id.scrutiny_note', help='What reviewers expect of this use case.')
    root_id = fields.Many2one('connect.provisioning.request', help='The first step of the plan.')
    price_estimate = fields.Monetary(
        currency_field='currency_id',
        help='Expected charge for each priced step. The carrier does not state it before the submission.')
    currency_id = fields.Many2one(related='company_id.currency_id', help='The company currency.')
    cap_note = fields.Char(compute='_compute_plan', help='What is left of the monthly cap.')

    # Step 1: the brand, shown and edited in place
    entity_type = fields.Selection(related='brand_id.entity_type', readonly=False, help='The registry type of the business.')
    brand_name = fields.Char(related='brand_id.brand_name', readonly=False, help='The name customers know.')
    company_name = fields.Char(related='brand_id.company_name', readonly=False, help='The legal name on the EIN record.')
    ein = fields.Char(related='brand_id.ein', readonly=False, help='The federal tax ID, formatted 12-3456789.')
    phone = fields.Char(related='brand_id.phone', readonly=False, help='The brand phone in E.164 form.')
    street = fields.Char(related='brand_id.street', readonly=False, help='The brand street address.')
    city = fields.Char(related='brand_id.city', readonly=False, help='The brand city.')
    state = fields.Char(related='brand_id.state', readonly=False, help='The two letter state code.')
    postal_code = fields.Char(related='brand_id.postal_code', readonly=False, help='The brand postal code.')
    country = fields.Char(related='brand_id.country', readonly=False, help='The two letter country code.')
    email = fields.Char(related='brand_id.email', readonly=False, help='The brand contact email.')
    website = fields.Char(related='brand_id.website', readonly=False, help='The brand website.')
    vertical = fields.Selection(related='brand_id.vertical', readonly=False, help='The registry industry of the brand.')
    attest_legal_name = fields.Boolean(related='brand_id.attest_legal_name', readonly=False, help='The legal name matches the EIN record.')
    attest_actual_sender = fields.Boolean(related='brand_id.attest_actual_sender', readonly=False, help='This company is the sender of the texts.')
    registration_route = fields.Selection(related='brand_id.registration_route', readonly=False, help='Where the registration is made.')
    attest_csp_of_record = fields.Boolean(related='brand_id.attest_csp_of_record', readonly=False, help='VoiceTel is the CSP of record for this brand.')

    # Step 3: the messages
    program_name = fields.Char(related='campaign_id.program_name', readonly=False, help='The name of the texting program.')
    frequency_text = fields.Char(related='campaign_id.frequency_text', readonly=False, help='The message frequency sentence.')
    description = fields.Text(related='campaign_id.description', readonly=False, help='What the campaign does.')
    message_flow = fields.Text(related='campaign_id.message_flow', readonly=False, help='How people opt in.')
    sample_1 = fields.Text(related='campaign_id.sample_1', readonly=False, help='A sample message.')
    sample_2 = fields.Text(related='campaign_id.sample_2', readonly=False, help='A second sample message.')
    sample_3 = fields.Text(related='campaign_id.sample_3', readonly=False, help='A third sample message.')
    sample_4 = fields.Text(related='campaign_id.sample_4', readonly=False, help='A fourth sample message.')
    sample_5 = fields.Text(related='campaign_id.sample_5', readonly=False, help='A fifth sample message.')
    help_message = fields.Text(related='campaign_id.help_message', readonly=False, help='The reply to HELP.')
    optout_message = fields.Text(related='campaign_id.optout_message', readonly=False, help='The reply to STOP.')
    optin_message = fields.Text(related='campaign_id.optin_message', readonly=False, help='The confirmation after opting in.')
    embedded_link = fields.Boolean(related='campaign_id.embedded_link', help='A sample carries a link. Computed.')
    embedded_phone = fields.Boolean(related='campaign_id.embedded_phone', help='A sample carries a phone number. Computed.')

    # Step 4: the pages
    privacy_policy_url = fields.Char(related='campaign_id.privacy_policy_url', help='The privacy page the campaign cites.')
    terms_url = fields.Char(related='campaign_id.terms_url', help='The program terms page the campaign cites.')
    optin_url = fields.Char(related='campaign_id.optin_url', help='The opt-in page of the campaign.')
    optin_published = fields.Boolean(related='campaign_id.optin_published', readonly=False, help='The opt-in page takes sign-ups.')
    privacy_disclosure_id = fields.Many2one(
        'connect.provisioning.disclosure', compute='_compute_disclosures', help='The texting privacy clause.')
    terms_disclosure_id = fields.Many2one(
        'connect.provisioning.disclosure', compute='_compute_disclosures', help='The texting program terms.')
    optin_disclosure_id = fields.Many2one(
        'connect.provisioning.disclosure', compute='_compute_disclosures', help='The opt-in disclosure.')

    # Findings, plan and timing
    finding_ids = fields.Many2many(
        'connect.provisioning.finding', compute='_compute_findings', help='Compliance findings on the brand, campaign and plan.')
    plan_ids = fields.Many2many(
        'connect.provisioning.request', compute='_compute_plan', help='The steps of the plan.')
    timing_text = fields.Text(compute='_compute_timing_text', help='What is known about how long registration takes.')
    is_manager = fields.Boolean(compute='_compute_is_manager', help='The user can confirm and accept warnings.')

    # ------------------------------------------------------------------
    # defaults and computed
    # ------------------------------------------------------------------

    @api.model
    def _default_brand_id(self):
        Brand = self.env['connect.provisioning.brand']
        brand = Brand.search([('company_id', '=', self.env.company.id)], order='id desc', limit=1)
        return brand or Brand.create({})

    @api.depends('company_id', 'campaign_id')
    def _compute_disclosures(self):
        Disclosure = self.env['connect.provisioning.disclosure']
        for wizard in self:
            for kind, name in (('privacy_sms', 'privacy_disclosure_id'), ('sms_terms', 'terms_disclosure_id'),
                               ('optin', 'optin_disclosure_id')):
                domain = [('company_id', '=', wizard.company_id.id), ('kind', '=', kind)]
                found = Disclosure.search(domain + [('state', '=', 'published')], limit=1) \
                    or Disclosure.search(domain + [('state', '=', 'draft')], order='version desc', limit=1)
                wizard[name] = found

    @api.depends('brand_id', 'campaign_id', 'root_id', 'step')
    def _compute_findings(self):
        Finding = self.env['connect.provisioning.finding']
        for wizard in self:
            findings = Finding
            for record in (wizard.brand_id, wizard.campaign_id):
                if record:
                    findings |= Finding.search([('res_model', '=', record._name), ('res_id', '=', record.id)])
            if wizard.root_id:
                findings |= wizard.root_id._plan_findings()
            wizard.finding_ids = findings

    @api.depends('root_id', 'step')
    def _compute_plan(self):
        for wizard in self:
            root = wizard.root_id
            wizard.plan_ids = root._plan() if root else False
            remaining = root._cap_remaining() if root else None
            if not root:
                wizard.cap_note = ''
            elif remaining is None:
                wizard.cap_note = _('Not set. Priced requests are refused until a manager sets the monthly cap.')
            else:
                wizard.cap_note = _('%.2f left of the monthly cap.', remaining)

    @api.depends('registration_route')
    def _compute_timing_text(self):
        for wizard in self:
            lines = [
                '%s: %s' % (label, t.value) for label, t in (
                    ('Brand vetting', timing.TIMING['brand_vetting']),
                    ('Campaign review', timing.TIMING['campaign_review']),
                    ('Carrier enablement', timing.TIMING['carrier_enablement']))]
            lines.append(_('Status is polled after you submit, so nobody has to go back to the carrier.'))
            wizard.timing_text = '\n'.join(lines)

    def _compute_is_manager(self):
        manager = self.env.user.has_group('connect_provisioning.group_provisioning_manager')
        for wizard in self:
            wizard.is_manager = manager

    # ------------------------------------------------------------------
    # moving between steps
    # ------------------------------------------------------------------

    def _reopen(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'name': _('Register for texting'), 'res_model': self._name,
            'res_id': self.id, 'view_mode': 'form', 'target': 'new',
        }

    def _ensure_campaign(self):
        self.ensure_one()
        if self.campaign_id:
            return
        brand = self.brand_id
        self.campaign_id = self.env['connect.provisioning.campaign'].create({
            'company_id': self.company_id.id, 'brand_id': brand.id,
            'carrier': 'voicetel' if brand.registration_route == 'voicetel_csp' else 'textable',
            'program_name': brand.brand_name,
        })

    def _recheck(self):
        engine.evaluate([r for r in (self.brand_id, self.campaign_id) if r])

    def action_next(self):
        self.ensure_one()
        step = self.step
        if step == '1':
            if not self.brand_id.vertical:
                raise UserError(_('Pick the industry of the brand.'))
            self._ensure_campaign()
            self.campaign_id.carrier = 'voicetel' if self.registration_route == 'voicetel_csp' else 'textable'
            if not self.template_id:
                self.template_id = self.env['connect.provisioning.campaign.template'].search([], limit=1)
        elif step == '2':
            if not self.template_id:
                raise UserError(_('Pick the use case that fits the texts you send.'))
            if self.campaign_id.template_id != self.template_id:
                self.campaign_id._apply_template(self.template_id)
        elif step == '3':
            self._recheck()
        elif step == '4':
            self._build_plan()
        self.step = str(int(step) + 1)
        return self._reopen()

    def action_back(self):
        self.ensure_one()
        self.step = str(int(self.step) - 1)
        return self._reopen()

    def action_check(self):
        """Fetch our own public pages and run every rule on the brand and campaign."""
        self.ensure_one()
        self._recheck()
        return self._reopen()

    # ------------------------------------------------------------------
    # the plan
    # ------------------------------------------------------------------

    def _clear_plan(self):
        self.root_id._check_plan_editable()
        plan = self.root_id.sudo()._plan()
        for request in plan:
            if request.state == 'review':
                request._return_to_draft(_('The wizard changed the plan.'))
        plan.filtered(lambda r: r.state == 'draft').unlink()
        self.root_id = False

    def _build_plan(self):
        self.ensure_one()
        if self.root_id:
            self._clear_plan()
        brand, campaign = self.brand_id, self.campaign_id
        company = {'company_id': self.company_id.id}
        if brand.registration_route == 'voicetel_csp':
            common = dict(company, carrier='voicetel')
            steps = []
            if brand.registry_state not in VERIFIED_STATES:
                steps += [dict(common, action='brand_submit', brand_id=brand.id),
                          dict(common, action='brand_register', brand_id=brand.id)]
            steps += [dict(common, action='campaign_submit', brand_id=brand.id, campaign_id=campaign.id),
                      dict(common, action='campaign_register', brand_id=brand.id, campaign_id=campaign.id)]
        else:
            steps = [dict(company, carrier='textable', action='packet', brand_id=brand.id,
                          campaign_id=campaign.id, payload={'kind': 'brand_campaign'})]
        root = self.env['connect.provisioning.request']._create_plan(steps)
        root.action_review()
        if self.price_estimate:
            root._recheck_plan(self.price_estimate)
        self.root_id = root

    def action_recheck(self):
        self.ensure_one()
        self.root_id._recheck_plan(self.price_estimate)
        return self._reopen()

    def _check_no_blocks(self):
        blocks = self.root_id._plan_findings().filtered(lambda f: f.severity == 'block' and f.state == 'open')
        if blocks:
            raise UserError(_('Fix these before submitting:\n%s', '\n'.join(
                '%s: %s' % (f.rule_code, f.message) for f in blocks)))

    def action_submit_for_approval(self):
        self.ensure_one()
        self._check_no_blocks()
        return self.root_id.action_request_approval()

    def action_confirm(self):
        self.ensure_one()
        self.root_id.action_confirm()
        return self.root_id.action_open_form()
