from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models.brand import phone_npa

STEPS = [
    ('1', 'What it is for'), ('2', 'Find a number'), ('3', 'Texting'), ('4', 'Review'), ('5', 'Submit')]


class ProvisioningNumberWizardLine(models.TransientModel):
    _name = 'connect.provisioning.number.wizard.line'
    _description = 'Number search result'

    wizard_id = fields.Many2one('connect.provisioning.number.wizard', required=True, ondelete='cascade', help='The wizard that searched.')
    e164 = fields.Char(string='Number', help='The number in E.164 form.')
    city = fields.Char(help='The city of the number.')
    region = fields.Char(help='The state or province of the number.')
    rate_center = fields.Char(help='The rate center of the number.')
    picked = fields.Boolean(compute='_compute_picked', help='This is the number the wizard will order.')

    @api.depends('wizard_id.picked_e164', 'e164')
    def _compute_picked(self):
        for line in self:
            line.picked = bool(line.e164) and line.e164 == line.wizard_id.picked_e164

    def action_pick(self):
        self.ensure_one()
        self.wizard_id.picked_e164 = self.e164
        return self.wizard_id._reopen()


class ProvisioningNumberWizard(models.TransientModel):
    _name = 'connect.provisioning.number.wizard'
    _description = 'Get a number'

    step = fields.Selection(STEPS, default='1', required=True, help='The step the wizard is on.')
    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company, help='The company the number is for.')
    carrier = fields.Selection(
        selection='_selection_carrier', default=lambda self: self._default_carrier(),
        help='Whose account buys the number.')
    use = fields.Selection(
        [('voice', 'Calls'), ('text', 'Texts'), ('both', 'Calls and texts')], default='voice', required=True,
        help='What the number is for.')
    assignee_kind = fields.Selection(
        [('person', 'A person'), ('agent', 'An AI agent')], default='person', required=True,
        help='Who answers the line.')
    allowed_user_ids = fields.Many2many(
        'res.users', compute='_compute_allowed_user_ids', help='The people this carrier can give a line to.')
    assignee_user_id = fields.Many2one(
        'res.users', string='Person', domain="[('id', 'in', allowed_user_ids)]", help='The person who gets the line.')
    assignee_agent_ref = fields.Reference(
        selection='_selection_agent_ref', string='AI agent', help='The AI agent that answers the line.')
    line_kind = fields.Selection(
        [('direct', 'Direct line'), ('extension', 'Extension')], default='direct', required=True,
        help='A direct line, or an extension on the person\'s phone system.')
    extension = fields.Char(help='The extension number. Empty picks the first free one.')
    agent_available = fields.Boolean(compute='_compute_capabilities', help='An AI agent can take this line.')
    extension_available = fields.Boolean(compute='_compute_capabilities', help='This carrier can give an extension.')
    carrier_note = fields.Char(compute='_compute_capabilities', help='What this carrier says about itself.')
    carrier_not_ready = fields.Char(compute='_compute_capabilities', help='Why this carrier is not ready, when it is not.')
    area_code = fields.Char(default=lambda self: self._default_area_code(), help='The three digit area code to search.')
    quantity = fields.Integer(default=10, help='How many numbers to list.')
    state_code = fields.Char(
        default=lambda self: self.env.company.state_id.code or '', help='The state to buy in.')
    starts_with = fields.Char(
        default=lambda self: '1' + self._default_area_code() if self._default_area_code() else '',
        help='The digits the number starts with, including the leading 1.')
    line_ids = fields.One2many(
        'connect.provisioning.number.wizard.line', 'wizard_id', string='Numbers found', help='What the search found.')
    searched = fields.Boolean(help='The carrier was asked for numbers.')
    picked_e164 = fields.Char(string='Chosen number', help='The number that will be ordered.')
    campaign_id = fields.Many2one(
        'connect.provisioning.campaign', string='Texting campaign',
        domain="[('company_id', '=', company_id), ('registry_state', 'in', ('approved', 'in_review', 'submitted', 'packet_sent'))]",
        help='The campaign to attach the number to once it is approved.')
    price_estimate = fields.Monetary(
        currency_field='currency_id', help='Expected charge. The carrier does not state it before the order.')
    currency_id = fields.Many2one(related='company_id.currency_id', help='The company currency.')
    root_id = fields.Many2one('connect.provisioning.request', help='The first step of the plan.')
    plan_ids = fields.Many2many(
        'connect.provisioning.request', compute='_compute_plan', help='The steps of the plan.')
    finding_ids = fields.Many2many(
        'connect.provisioning.finding', compute='_compute_plan', help='Compliance findings on the plan.')
    cap_note = fields.Char(compute='_compute_plan', help='What is left of the monthly cap.')
    is_manager = fields.Boolean(compute='_compute_is_manager', help='The user can confirm and accept warnings.')

    # ------------------------------------------------------------------
    # defaults and computed
    # ------------------------------------------------------------------

    @api.model
    def _selection_carrier(self):
        return self.env['connect.provisioning.request']._installed_carriers()

    @api.model
    def _selection_agent_ref(self):
        return self.env['connect.provisioning.request']._selection_agent_ref()

    @api.model
    def _default_carrier(self):
        Request = self.env['connect.provisioning.request']
        installed = [key for key, _label in Request._installed_carriers()]
        ready = [key for key in installed
                 if (Request._adapter(key).capabilities(self.env.company.id) or {}).get('ready')]
        if len(ready) == 1:
            return ready[0]
        if 'voicetel' in installed:
            return 'voicetel'
        return installed[0] if installed else False

    @api.model
    def _default_area_code(self):
        return phone_npa(self.env.company.phone)

    def _capabilities(self):
        self.ensure_one()
        if not self.carrier:
            return {}
        return self.env['connect.provisioning.request']._adapter(self.carrier).capabilities(self.company_id.id) or {}

    @api.depends('carrier', 'company_id')
    def _compute_capabilities(self):
        for wizard in self:
            caps = wizard._capabilities()
            wizard.agent_available = 'mnx.agent' in wizard.env and wizard.carrier != 'textable'
            wizard.extension_available = bool(caps.get('extension'))
            wizard.carrier_note = caps.get('notes') or ''
            wizard.carrier_not_ready = '' if caps.get('ready', True) else (caps.get('not_ready_reason') or '')

    @api.depends('carrier')
    def _compute_allowed_user_ids(self):
        for wizard in self:
            if wizard.carrier in ('voicetel', 'textable'):
                wizard.allowed_user_ids = wizard.env['connect.user'].sudo().search([]).mapped('user')
            else:
                wizard.allowed_user_ids = wizard.env['res.users'].search([('share', '=', False)])

    def _compute_is_manager(self):
        manager = self.env.user.has_group('connect_provisioning.group_provisioning_manager')
        for wizard in self:
            wizard.is_manager = manager

    @api.depends('root_id', 'root_id.state', 'step')
    def _compute_plan(self):
        for wizard in self:
            root = wizard.root_id
            wizard.plan_ids = root._plan() if root else False
            wizard.finding_ids = root._plan_findings() if root else False
            remaining = root._cap_remaining() if root else None
            if not root:
                wizard.cap_note = ''
            elif remaining is None:
                wizard.cap_note = _('Not set. Priced requests are refused until a manager sets the monthly cap.')
            else:
                wizard.cap_note = _('%.2f left of the monthly cap.', remaining)

    # ------------------------------------------------------------------
    # moving between steps
    # ------------------------------------------------------------------

    def _reopen(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'name': _('Get a number'), 'res_model': self._name,
            'res_id': self.id, 'view_mode': 'form', 'target': 'new',
        }

    def _next_step(self):
        step = int(self.step) + 1
        if step == 3 and self.use == 'voice':
            step = 4
        return str(step)

    def _previous_step(self):
        step = int(self.step) - 1
        if step == 3 and self.use == 'voice':
            step = 2
        return str(step)

    def _check_step(self):
        self.ensure_one()
        if self.step == '1':
            if not self.carrier:
                raise UserError(_('Install a carrier module first.'))
            if self.assignee_kind == 'person' and not self.assignee_user_id:
                raise UserError(_('Pick the person who gets the line.'))
            if self.assignee_kind == 'agent':
                if self.use == 'text':
                    raise UserError(_('An AI agent cannot take a text-only line.'))
                if not self.assignee_agent_ref:
                    raise UserError(_('Pick the AI agent who answers the line.'))
            if self.line_kind == 'extension' and not self._capabilities().get('extension'):
                raise UserError(_('This carrier cannot give an extension. Pick a direct line.'))
        elif self.step == '2' and self.carrier == 'voicetel' and not self.picked_e164:
            raise UserError(_('Search, then pick the number to order.'))
        elif self.step == '3' and self.use != 'voice' and not self.campaign_id:
            raise UserError(_('Pick the texting campaign, or open Register for texting and come back.'))

    def action_next(self):
        self.ensure_one()
        self._check_step()
        target = self._next_step()
        if target == '4':
            self._build_plan()
        if target == '5':
            self.root_id._recheck_plan(self.price_estimate)
            blocks = self.root_id._plan_findings().filtered(lambda f: f.severity == 'block' and f.state == 'open')
            if blocks:
                raise UserError(_('Fix these before submitting:\n%s', '\n'.join(
                    '%s: %s' % (f.rule_code, f.message) for f in blocks)))
        self.step = target
        return self._reopen()

    def action_back(self):
        self.ensure_one()
        self.step = self._previous_step()
        return self._reopen()

    def action_recheck(self):
        self.ensure_one()
        self.root_id._recheck_plan(self.price_estimate)
        return self._reopen()

    def action_search(self):
        """The only carrier call this wizard makes before a manager confirms: one inventory search."""
        self.ensure_one()
        if self.carrier != 'voicetel':
            raise UserError(_('This carrier has no number search.'))
        area_code = (self.area_code or '').strip()
        if len(area_code) != 3 or not area_code.isdigit():
            raise UserError(_('Enter a three digit area code.'))
        result = self.env['connect.provisioning.request']._adapter(self.carrier).search(
            self.company_id.id, area_code, self.quantity or 10)
        if not result.get('ok'):
            raise UserError(result.get('detail') or _('The search failed.'))
        self.line_ids.unlink()
        self.picked_e164 = False
        self.env['connect.provisioning.number.wizard.line'].create([
            {'wizard_id': self.id, 'e164': row.get('e164'), 'city': row.get('city'),
             'region': row.get('region'), 'rate_center': row.get('rate_center')}
            for row in (result.get('data') or {}).get('numbers', [])])
        self.searched = True
        return self._reopen()

    # ------------------------------------------------------------------
    # the plan
    # ------------------------------------------------------------------

    def _clear_plan(self):
        self.root_id._check_plan_editable()
        for request in self.root_id.sudo()._plan():
            if request.state == 'review':
                request._return_to_draft(_('The wizard changed the plan.'))
        self.root_id.sudo()._plan().filtered(lambda r: r.state == 'draft').unlink()
        self.root_id = False

    def _build_plan(self):
        self.ensure_one()
        if self.root_id:
            self._clear_plan()
        Request = self.env['connect.provisioning.request']
        common = {'company_id': self.company_id.id, 'carrier': self.carrier}
        steps = []
        if self.carrier == 'voicetel':
            steps.append(dict(common, action='order', e164=self.picked_e164,
                              payload={'numbers': [self.picked_e164], 'route': 'voiceml'}))
        elif self.carrier == 'apidaze':
            steps.append(dict(common, action='order', payload={
                'state': self.state_code or None, 'starts_with': self.starts_with or None}))
        else:
            steps.append(dict(common, action='packet', payload={
                'kind': 'number', 'use': self.use, 'area_code': self.area_code or ''}))
        agent = self.assignee_agent_ref if self.assignee_kind == 'agent' else False
        steps.append(dict(
            common, action='assign', line_kind=self.line_kind,
            assignee_user_id=self.assignee_user_id.id if self.assignee_kind == 'person' else False,
            assignee_agent_ref='%s,%d' % (agent._name, agent.id) if agent else False,
            extension=self.extension if self.line_kind == 'extension' else False))
        if self.use != 'voice' and self.campaign_id:
            steps.append(dict(common, action='attach', campaign_id=self.campaign_id.id,
                              brand_id=self.campaign_id.brand_id.id))
        root = Request._create_plan(steps)
        root.action_review()
        if self.price_estimate:
            root._recheck_plan(self.price_estimate)
        self.root_id = root

    def action_submit_for_approval(self):
        self.ensure_one()
        return self.root_id.action_request_approval()

    def action_confirm(self):
        self.ensure_one()
        self.root_id.action_confirm()
        return self.root_id.action_open_form()
