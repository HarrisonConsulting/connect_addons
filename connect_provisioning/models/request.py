import json
import logging
import re
from datetime import timedelta

import pytz
from dateutil.relativedelta import relativedelta
from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..compliance import engine
from ..compliance.rules import VERIFIED_STATES
from ..tools import request_key as keys
from ..tools import timing
from .brand import BRAND_STATES
from .campaign import CAMPAIGN_STATES

_logger = logging.getLogger(__name__)

CARRIERS = [
    ('voicetel', 'VoiceTel'), ('apidaze', 'APIdaze'), ('textable', 'Textable (provider of record)')]
ACTIONS = [
    ('order', 'Order a number'), ('release', 'Release a number'), ('brand_submit', 'Submit the brand'),
    ('brand_register', 'Register the brand with the networks'), ('campaign_submit', 'Submit the campaign'),
    ('campaign_register', 'Register the campaign with the networks'), ('attach', 'Attach a number to the campaign'),
    ('detach', 'Detach a number from the campaign'), ('assign', 'Assign the number'),
    ('packet', 'Send a registration packet')]
STATES = [
    ('draft', 'Draft'), ('review', 'In review'), ('queued', 'Confirmed'), ('in_flight', 'Sending'),
    ('waiting', 'Waiting for the carrier'), ('done', 'Done'), ('failed', 'Failed'), ('cancelled', 'Cancelled')]

PRICED_ACTIONS = ('order', 'brand_submit', 'campaign_submit')
LOCAL_ACTIONS = ('assign', 'packet')
NO_QUOTE_ACTIONS = LOCAL_ACTIONS + ('attach', 'detach', 'brand_register', 'campaign_register')
# Written only by the server's own steps (review, confirm, submit, poll), never by a person's create or write.
SERVER_FIELDS = frozenset({
    'state', 'payload_frozen', 'payload_resolved', 'request_key', 'payload_fingerprint', 'attempt',
    'price_quoted', 'price_stated_by', 'quote_detail', 'price_charged', 'approved_by', 'approved_at',
    'submitted_at', 'done_at', 'next_poll_at', 'poll_count', 'carrier_ref', 'carrier_status', 'result',
    'retryable', 'error_code', 'error_detail'})
PLAN_EDIT_STATES = ('draft', 'review')
SPEND_STATES = ('queued', 'in_flight', 'waiting', 'done')
STALE_AFTER = timedelta(minutes=30)
POLL_BATCH = 200
STATUS_MANY_CHUNK = 100
SECRET_KEY_RE = re.compile(r'(?i)key|secret|token|authorization|password|bearer')

RESULT_DEFAULTS = {
    'ok': False, 'state': None, 'carrier_ref': None, 'carrier_status': None, 'price': None,
    'currency': None, 'price_stated_by': 'unknown', 'detail': '', 'data': {}, 'error_code': None,
    'retryable': False, 'final': False,
}


def _redact(value):
    """A copy of a carrier body with every key, secret and token removed."""
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items() if not SECRET_KEY_RE.search(str(k))}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def _normalise_result(result):
    if not isinstance(result, dict):
        return dict(RESULT_DEFAULTS, error_code='bad_result', detail='The carrier module returned no result.')
    return dict(RESULT_DEFAULTS, **result)


class ProvisioningRequest(models.Model):
    _name = 'connect.provisioning.request'
    _description = 'Numbers and texting request'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'

    _request_key_unique = models.Constraint(
        'UNIQUE (request_key)', 'This request key was already used for a carrier call.')
    _open_fingerprint_unique = models.UniqueIndex(
        "(payload_fingerprint) WHERE state NOT IN ('cancelled', 'failed')",
        'The same order or registration is already open.')

    name = fields.Char(default='/', copy=False, readonly=True, help='The request number.')
    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company, index=True,
        help='The company whose carrier account this request uses.')
    currency_id = fields.Many2one(related='company_id.currency_id', help='The company currency.')
    carrier = fields.Selection(CARRIERS, required=True, help='Whose adapter sends this request.')
    action = fields.Selection(ACTIONS, required=True, help='What this step does.')
    state = fields.Selection(STATES, default='draft', required=True, copy=False, index=True, tracking=True,
                             help='Where the request is. Only a manager confirms a request in review.')
    parent_id = fields.Many2one(
        'connect.provisioning.request', string='Plan', ondelete='cascade', index=True,
        help='The first step of the plan this step belongs to.')
    step_ids = fields.One2many(
        'connect.provisioning.request', 'parent_id', string='Steps', help='The steps that follow this one, in order.')
    sequence = fields.Integer(default=10, help='The order of this step in its plan.')
    payload = fields.Json(copy=False, help='The draft payload.')
    payload_frozen = fields.Json(copy=False, help='The payload the reviewer saw, and the payload that is sent.')
    payload_resolved = fields.Json(copy=False, help='The payload with the ids earlier steps returned.')
    payload_text = fields.Text(compute='_compute_payload_text', help='The payload as readable text.')
    request_key = fields.Char(copy=False, readonly=True, help='Identifies one carrier call. The carrier replays its answer for a repeated key.')
    payload_fingerprint = fields.Char(copy=False, readonly=True, help='The same hash without the attempt, so one order cannot be open twice.')
    attempt = fields.Integer(default=1, copy=False, help='Starts at 1; a retry the carrier states changed nothing adds one.')
    price_quoted = fields.Monetary(copy=False, help='The price the carrier stated before the call.')
    price_estimate = fields.Monetary(
        copy=False, help='Expected charge. The carrier does not state it before the order.')
    price_charged = fields.Monetary(copy=False, help='The charge the carrier reported after the call.')
    price_stated_by = fields.Selection(
        [('carrier', 'Carrier'), ('unknown', 'Not stated before the order')], default='unknown', required=True,
        copy=False, help='Whether the carrier states the price before the call.')
    quote_detail = fields.Char(copy=False, help='What the carrier said when asked for a quote.')
    approved_by = fields.Many2one('res.users', copy=False, readonly=True, help='The manager who confirmed the request.')
    approved_at = fields.Datetime(copy=False, readonly=True, help='When a manager confirmed the request.')
    submitted_at = fields.Datetime(copy=False, readonly=True, help='When the call to the carrier started.')
    done_at = fields.Datetime(copy=False, readonly=True, help='When the request finished.')
    next_poll_at = fields.Datetime(copy=False, help='The earliest the carrier status is read again.')
    poll_count = fields.Integer(copy=False, help='How many times the status was read.')
    e164 = fields.Char(string='Number', help='The phone number in E.164 form.')
    confirm_e164 = fields.Char(help='For a release, type the number again to confirm.')
    brand_id = fields.Many2one('connect.provisioning.brand', string='Brand', index=True, help='The texting brand.')
    campaign_id = fields.Many2one('connect.provisioning.campaign', string='Campaign', index=True, help='The texting campaign.')
    assignee_user_id = fields.Many2one('res.users', string='Person', help='The person who gets the line.')
    assignee_agent_ref = fields.Reference(
        selection='_selection_agent_ref', string='AI agent', help='The AI agent that answers the line.')
    line_kind = fields.Selection(
        [('direct', 'Direct line'), ('extension', 'Extension')], help='A direct line, or an extension.')
    extension = fields.Char(help='The extension number, when the line is an extension.')
    carrier_ref = fields.Char(copy=False, help='The carrier\'s id for this object.')
    carrier_status = fields.Char(copy=False, help='The carrier\'s own status word.')
    result = fields.Json(copy=False, help='The carrier answer with keys and secrets removed.')
    retryable = fields.Boolean(copy=False, help='The carrier states nothing changed, so a retry is safe.')
    error_code = fields.Char(copy=False, help='The failure code.')
    error_detail = fields.Char(copy=False, help='The failure in one sentence.')
    finding_ids = fields.Many2many(
        'connect.provisioning.finding', compute='_compute_finding_ids', string='Findings',
        help='Compliance findings on this request and what it registers.')
    open_finding_count = fields.Integer(compute='_compute_finding_ids', help='Open findings.')
    timing_note = fields.Char(compute='_compute_timing_note', help='What is known about how long this step takes.')

    # ------------------------------------------------------------------
    # computed
    # ------------------------------------------------------------------

    @api.model
    def _selection_agent_ref(self):
        return [('mnx.agent', 'AI agent')] if 'mnx.agent' in self.env else []

    def _compute_payload_text(self):
        for request in self:
            data = request.payload_frozen or request.payload
            request.payload_text = json.dumps(data, indent=2, sort_keys=True) if data else ''

    def _compute_timing_note(self):
        for request in self:
            request.timing_note = timing.timing_note(request.carrier, request.action)

    def _display_subjects(self):
        self.ensure_one()
        return [r for r in (self, self.brand_id, self.campaign_id) if r]

    def _compute_finding_ids(self):
        Finding = self.env['connect.provisioning.finding'].sudo()
        for request in self:
            findings = Finding
            if request.id:
                for subject in request._display_subjects():
                    findings |= Finding.search([('res_model', '=', subject._name), ('res_id', '=', subject.id)])
            request.finding_ids = findings
            request.open_finding_count = len(findings.filtered(lambda f: f.state == 'open'))

    # ------------------------------------------------------------------
    # adapters
    # ------------------------------------------------------------------

    def _adapter(self, carrier):
        """The registry model that serves a carrier, or a plain message to install it."""
        name = 'connect.%s.provisioning' % carrier
        if name in self.env:
            return self.env[name]
        label = dict(CARRIERS).get(carrier, carrier)
        raise UserError(_('Install the %s module first.', label))

    @api.model
    def _installed_carriers(self):
        installed = []
        for key, label in CARRIERS:
            try:
                self._adapter(key)
            except UserError:
                continue
            installed.append((key, label))
        return installed

    def _capabilities(self):
        self.ensure_one()
        return self._adapter(self.carrier).capabilities(self.company_id.id) or {}

    # ------------------------------------------------------------------
    # create, write and guards
    # ------------------------------------------------------------------

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            vals_list = [{k: v for k, v in vals.items() if k not in SERVER_FIELDS} for vals in vals_list]
        for vals in vals_list:
            if not vals.get('name') or vals['name'] == '/':
                vals['name'] = self.env['ir.sequence'].next_by_code('connect.provisioning.request') or '/'
        return super().create(vals_list)

    def write(self, vals):
        if not self.env.su:
            if SERVER_FIELDS & set(vals):
                raise AccessError(_('The request moves through its states by itself. Use its buttons.'))
            if 'price_estimate' in vals and any(request.state not in PLAN_EDIT_STATES for request in self):
                raise AccessError(_('The expected charge of a confirmed request does not change.'))
            if 'payload' in vals and any(request.state != 'draft' for request in self):
                raise UserError(_('The payload of a reviewed request does not change. Return it to draft first.'))
        return super().write(vals)

    def unlink(self):
        if any(request.state not in ('draft', 'cancelled') for request in self):
            raise UserError(_('Only a draft or cancelled request can be deleted.'))
        return super().unlink()

    def _check_manager(self):
        if not self.env.su and not self.env.user.has_group('connect_provisioning.group_provisioning_manager'):
            raise AccessError(_('Only a provisioning manager can do this.'))

    @api.model
    def _create_plan(self, steps):
        """Create a plan from step values: the first is the root, the rest follow it in order."""
        root = self.create(steps[0])
        for index, vals in enumerate(steps[1:], 1):
            self.create(dict(vals, parent_id=root.id, sequence=10 * index))
        return root

    def _check_plan_owner(self):
        """A wizard works on a plan its user made; a manager works on any."""
        if self.env.su or self.env.user.has_group('connect_provisioning.group_provisioning_manager'):
            return
        for request in self:
            if (request.parent_id or request).create_uid != self.env.user:
                raise AccessError(_('This plan belongs to someone else.'))

    def _check_plan_editable(self):
        """The plan is the caller's and has not been confirmed."""
        self._check_plan_owner()
        for request in self:
            root = request.parent_id or request
            if any(step.state not in PLAN_EDIT_STATES for step in root._plan()):
                raise UserError(_('%s is confirmed and cannot be changed.', root.name))

    def _plan(self):
        """This request and the steps that follow it, in the order they run."""
        return (self | self.step_ids).sorted(lambda r: (bool(r.parent_id), r.sequence, r.id))

    def _ordered_plan(self):
        return (self.parent_id or self)._plan()

    def _previous_steps(self):
        self.ensure_one()
        plan = self._ordered_plan()
        if self not in plan:
            return self.browse()
        return plan[:list(plan.ids).index(self.id)]

    def _plan_e164(self):
        self.ensure_one()
        for request in (self | self._ordered_plan()):
            if request.e164:
                return request.e164
        return (self.payload_frozen or self.payload or {}).get('e164') or False

    # ------------------------------------------------------------------
    # payload, key, price
    # ------------------------------------------------------------------

    def _numbers_from_payload(self, payload):
        numbers = payload.get('numbers') or []
        return [n for n in numbers if n]

    def _npas(self):
        """Area codes this request names, for the toll-free check."""
        self.ensure_one()
        payload = self.payload_frozen or self.payload or {}
        digits = [re.sub(r'\D', '', n) for n in self._numbers_from_payload(payload)]
        digits += [re.sub(r'\D', '', self.e164 or '')]
        digits += [re.sub(r'\D', '', payload.get('starts_with') or '')]
        npas = set()
        for number in digits:
            number = number[1:] if len(number) in (4, 11) and number.startswith('1') else number
            if len(number) >= 3:
                npas.add(number[:3])
        return npas

    def _known_number_rows(self):
        """Rows of the carrier's own number model that hold this number."""
        self.ensure_one()
        model = 'connect.%s.number' % self.carrier
        if model not in self.env or not self.e164:
            return 0
        digits = re.sub(r'\D', '', self.e164)[-10:]
        Number = self.env[model].sudo().with_context(active_test=False)
        for field_name in ('e164', 'phone_number', 'number'):
            if field_name in Number._fields and Number._fields[field_name].type == 'char':
                if Number.search_count([(field_name, 'like', digits)]):
                    return 1
        return 0

    def _owns_number(self):
        self.ensure_one()
        landed = self.sudo().search_count([
            ('company_id', '=', self.company_id.id), ('action', '=', 'order'), ('state', '=', 'done'),
            ('e164', '=', self.e164)])
        return bool(landed or self._known_number_rows())

    def _database_uuid(self):
        return self.env['ir.config_parameter'].sudo().get_param('database.uuid') or ''

    def _resolved_payload(self):
        """The payload with the ids earlier steps returned filled in."""
        self.ensure_one()
        payload = dict(self.payload_frozen or self.payload or {})
        brand, campaign = self.brand_id or self.campaign_id.brand_id, self.campaign_id
        action = self.action
        if action == 'brand_register':
            payload['brand_id'] = brand.registry_brand_id or False
        elif action == 'campaign_submit' and brand.registry_brand_id:
            payload['brandId'] = brand.registry_brand_id
        elif action == 'campaign_register':
            payload['campaign_id'] = campaign.registry_campaign_id or False
            payload['brand_id'] = brand.registry_brand_id or False
        elif action in ('attach', 'detach'):
            payload['campaign_id'] = campaign.registry_campaign_id or False
            payload['e164'] = self._plan_e164()
        elif action == 'assign':
            payload['e164'] = self._plan_e164()
        return payload

    def _key_values(self):
        """The resolved payload, request key and open-duplicate fingerprint of this request."""
        self.ensure_one()
        database = self._database_uuid()
        payload = self._resolved_payload()
        frozen = dict(self.payload_frozen or {})
        frozen['_record'] = [self.brand_id.id, self.campaign_id.id, self.e164 or False]
        return {
            'payload_resolved': payload,
            'request_key': keys.request_key(
                database, self.company_id.id, self.carrier, self.action, payload, self.attempt),
            'payload_fingerprint': keys.payload_fingerprint(
                database, self.company_id.id, self.carrier, self.action, frozen),
        }

    def _assign_key(self):
        for request in self:
            request.sudo().write(request._key_values())

    def _duplicate_open(self, fingerprint):
        """Another request that is open on the same payload."""
        self.ensure_one()
        return self.sudo().search_count([
            ('payload_fingerprint', '=', fingerprint),
            ('state', 'not in', ('cancelled', 'failed')), ('id', '!=', self.id)])

    def _is_priced(self):
        self.ensure_one()
        if self.action in PRICED_ACTIONS:
            return True
        return self.action == 'release' and self.price_stated_by == 'carrier' and bool(self.price_quoted)

    def _spend_amount(self):
        """What this request costs: the charge the carrier reported, else the price it expects to charge."""
        self.ensure_one()
        if self.price_charged:
            return self.price_charged
        if not self._is_priced():
            return 0.0
        if self.action == 'release':
            return self.price_quoted or 0.0
        return self.price_quoted or self.price_estimate or 0.0

    def _month_bounds(self):
        """The current month in the company's timezone, as naive UTC datetimes."""
        self.ensure_one()
        zone = pytz.timezone(self.company_id.partner_id.tz or 'UTC')
        now = pytz.utc.localize(fields.Datetime.now()).astimezone(zone)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = start + relativedelta(months=1)
        to_utc = lambda value: value.astimezone(pytz.utc).replace(tzinfo=None)
        return to_utc(start), to_utc(end)

    def _month_spend(self):
        """What this company's other priced requests spend this month."""
        self.ensure_one()
        start, end = self._month_bounds()
        others = self.sudo().search([
            ('company_id', '=', self.company_id.id), ('state', 'in', SPEND_STATES),
            ('approved_at', '>=', start), ('approved_at', '<', end), ('id', '!=', self.id)])
        return sum(request._spend_amount() for request in others)

    def _cap_failure(self):
        """Why the spend cap refuses this request, or an empty string."""
        self.ensure_one()
        if not self._is_priced():
            return ''
        company = self.company_id
        cap = company.connect_provisioning_monthly_cap
        if not cap:
            return _('The monthly cap is not set, so priced requests are refused. A manager sets it in Settings.')
        if company.currency_id.name != 'USD':
            return _('The company currency is not US dollars, so priced requests are refused.')
        if self.price_stated_by == 'unknown' and not self.price_estimate > 0:
            return _('Enter the expected charge. The carrier does not state it before the order.')
        basis = self.price_quoted or self.price_estimate
        spend = self._month_spend()
        if spend + basis > cap:
            return _('This month has %(spend).2f committed and this request adds %(basis).2f, over the %(cap).2f cap.',
                     spend=spend, basis=basis, cap=cap)
        return ''

    def _check_spend_cap(self):
        for request in self:
            message = request._cap_failure()
            if message:
                raise UserError(_('NR-05: %s', message))

    # ------------------------------------------------------------------
    # review
    # ------------------------------------------------------------------

    def _gate_subjects(self):
        self.ensure_one()
        subjects = [self]
        kind = (self.payload_frozen or self.payload or {}).get('kind')
        if self.action in ('brand_submit', 'brand_register') and self.brand_id:
            subjects.append(self.brand_id)
        if self.action in ('campaign_submit', 'campaign_register') and self.campaign_id:
            subjects.append(self.campaign_id)
        if self.action == 'packet' and kind == 'brand_campaign':
            subjects += [r for r in (self.brand_id, self.campaign_id) if r]
        return subjects

    def _freeze(self):
        """Fix the payload from the records it comes from."""
        self.ensure_one()
        brand, campaign = self.brand_id or self.campaign_id.brand_id, self.campaign_id
        payload = dict(self.payload or {})
        action = self.action
        vals = {}
        if action == 'order':
            numbers = self._numbers_from_payload(payload)
            if numbers and not self.e164 and len(numbers) == 1:
                vals['e164'] = numbers[0]
        elif action == 'release':
            if re.sub(r'\D', '', self.confirm_e164 or '')[-10:] != re.sub(r'\D', '', self.e164 or '')[-10:] \
                    or not self.e164:
                raise UserError(_('Type the number to release into the confirmation field.'))
            payload = {'e164': self.e164}
        elif action == 'brand_submit':
            payload = brand._registry_payload()
        elif action == 'brand_register':
            payload = {'brand_id': brand.registry_brand_id or False, 'name': brand.brand_name}
        elif action == 'campaign_submit':
            payload = campaign._registry_payload()
        elif action == 'campaign_register':
            payload = {'campaign_id': campaign.registry_campaign_id or False,
                       'brand_id': brand.registry_brand_id or False, 'description': campaign.description}
        elif action in ('attach', 'detach'):
            payload = {'e164': self.e164 or payload.get('e164') or False,
                       'campaign_id': campaign.registry_campaign_id or False}
        elif action == 'assign':
            agent = self.assignee_agent_ref
            payload = {'e164': self._plan_e164(), 'line_kind': self.line_kind or 'direct',
                       'user_id': self.assignee_user_id.id or False, 'agent_id': agent.id if agent else False,
                       'extension': self.extension or False}
        elif action == 'packet':
            payload = self._render_packet(payload.get('kind') or 'brand_campaign')
        vals.update({'payload': payload, 'payload_frozen': payload})
        self.sudo().write(vals)

    def _quote(self):
        self.ensure_one()
        if self.action in NO_QUOTE_ACTIONS:
            return
        if self.action == 'campaign_submit' and not self.campaign_id.brand_id.registry_brand_id:
            return
        result = _normalise_result(
            self._adapter(self.carrier).quote(self.company_id.id, self.action, self.payload_frozen or {}))
        vals = {'quote_detail': result['detail']}
        if result['ok'] and result['price'] is not None:
            vals.update(price_quoted=result['price'], price_stated_by='carrier')
        else:
            vals.update(price_quoted=0.0, price_stated_by='unknown')
        self.sudo().write(vals)

    def action_review(self):
        plan = self._plan()
        for request in plan:
            if request.state != 'draft':
                raise UserError(_('%s is not a draft.', request.name))
        for request in plan:
            request._freeze()
        for request in plan:
            request._quote()
        for request in plan:
            engine.evaluate(request._gate_subjects())
        plan.sudo().write({'state': 'review'})
        return True

    def _return_to_draft(self, reason):
        Finding = self.env['connect.provisioning.finding'].sudo()
        for request in self:
            for subject in request._gate_subjects():
                Finding.search([('res_model', '=', subject._name), ('res_id', '=', subject.id)])._reset_acceptance()
        self.sudo().write({
            'state': 'draft', 'approved_by': False, 'approved_at': False, 'request_key': False,
            'payload_fingerprint': False, 'payload_frozen': False, 'payload_resolved': False})
        for request in self:
            request.sudo().message_post(body=_('Returned to draft. %s', reason))

    @api.model
    def _return_open_to_draft(self, domain, reason):
        self.sudo().search(domain + [('state', 'in', ('review', 'queued'))])._return_to_draft(reason)

    # ------------------------------------------------------------------
    # confirm
    # ------------------------------------------------------------------

    def _gate_failure(self):
        """The open findings, and a failing spend cap, that stop this request."""
        self.ensure_one()
        engine.evaluate(self._gate_subjects())
        Finding = self.env['connect.provisioning.finding'].sudo()
        messages = []
        for subject in self._gate_subjects():
            for finding in Finding.search([
                    ('res_model', '=', subject._name), ('res_id', '=', subject.id), ('state', '=', 'open')]):
                kind = _('Fix') if finding.severity == 'block' else _('Accept or fix')
                messages.append('%s %s: %s' % (kind, finding.rule_code, finding.message))
        return messages

    def action_confirm(self):
        self._check_manager()
        plan = self._plan()
        for request in plan:
            if request.state != 'review':
                raise UserError(_('%s is not in review.', request.name))
        for request in plan:
            failures = request._gate_failure()
            if failures:
                raise UserError(_('%(name)s cannot be confirmed.\n%(why)s', name=request.name, why='\n'.join(failures)))
            request._check_spend_cap()
            values = request._key_values()
            if request._duplicate_open(values['payload_fingerprint']):
                raise UserError(_('%s duplicates a request that is already open.', request.name))
            request.sudo().write(dict(
                values, state='queued', approved_by=self.env.user.id, approved_at=fields.Datetime.now()))
        self._trigger_submit()
        return True

    def _trigger_submit(self):
        cron = self.sudo().env.ref('connect_provisioning.ir_cron_submit', raise_if_not_found=False)
        if cron:
            cron._trigger()

    def action_cancel(self):
        for request in self._plan():
            if request.state not in ('draft', 'review', 'queued'):
                continue
            if request.state != 'draft':
                self._check_manager()
            if request.state == 'queued':
                self.env.cr.execute(
                    "SELECT id FROM connect_provisioning_request WHERE id = %s AND state = 'queued' "
                    "FOR UPDATE SKIP LOCKED", [request.id])
                if not self.env.cr.fetchone():
                    raise UserError(_('%s is being sent and cannot be cancelled.', request.name))
            request.sudo().write({'state': 'cancelled'})
        return True

    def action_retry(self):
        self._check_manager()
        for request in self:
            if request.state != 'failed':
                raise UserError(_('Only a failed request can be retried.'))
            vals = {}
            if request.error_code == 'outcome_unknown':
                idempotent = request._capabilities().get('idempotent_actions') or []
                if request.action not in idempotent:
                    raise UserError(_(
                        'The outcome is unknown and this action is not safe to repeat. '
                        'Sync from the carrier, then make a new request.'))
                if request.submitted_at and fields.Datetime.now() - request.submitted_at > timing.REPLAY_WINDOW:
                    raise UserError(_(
                        'The carrier no longer replays the answer for this request key, so a retry could charge '
                        'again. Sync the number state from the carrier, then make a new request.'))
            elif request.retryable:
                vals['attempt'] = request.attempt + 1
            else:
                raise UserError(_('The carrier did not say this failure is safe to retry. Make a new request.'))
            request.sudo().write(dict(vals, error_code=False, error_detail=False, retryable=False, submitted_at=False))
            values = request._key_values()
            if request._duplicate_open(values['payload_fingerprint']):
                raise UserError(_('%s duplicates a request that is already open.', request.name))
            request.sudo().write(dict(values, state='queued'))
        self._trigger_submit()
        return True

    # ------------------------------------------------------------------
    # packet, for a provider portal
    # ------------------------------------------------------------------

    def _render_packet(self, kind):
        """Attach the registration packet and return the payload that names it."""
        self.ensure_one()
        brand, campaign = self.brand_id or self.campaign_id.brand_id, self.campaign_id
        values = {
            'provisioning_request': self, 'brand': brand, 'campaign': campaign, 'company': self.company_id,
            'timing_note': timing.timing_note('textable', 'packet'),
            'brand_payload': brand._registry_payload() if brand else {},
            'campaign_payload': campaign._registry_payload() if campaign else {},
            'number_use': (self.payload or {}).get('use') or '',
            'area_code': (self.payload or {}).get('area_code') or '',
        }
        report = 'connect_provisioning.registration_packet_%s_report' % kind
        content, _report_type = self.env['ir.actions.report'].sudo()._render_qweb_pdf(
            report, [self.id], data=dict(values))
        Attachment = self.env['ir.attachment'].sudo()
        packet_attachment = Attachment.create({
            'name': '%s packet.pdf' % self.name, 'res_model': self._name, 'res_id': self.id,
            'raw': content, 'mimetype': 'application/pdf'})
        data = {'brand': values['brand_payload'], 'campaign': values['campaign_payload']}
        if kind == 'number':
            data = {'use': values['number_use'], 'area_code': values['area_code']}
        Attachment.create({
            'name': '%s packet.json' % self.name, 'res_model': self._name, 'res_id': self.id,
            'raw': json.dumps(data, indent=2, sort_keys=True).encode('utf-8'), 'mimetype': 'application/json'})
        return {'kind': kind, 'attachment_id': packet_attachment.id}

    def _managers(self):
        group = self.env.ref('connect_provisioning.group_provisioning_manager')
        return group.sudo().user_ids.filtered(lambda u: u.active and self.company_id in u.company_ids)

    def _run_packet(self):
        self.ensure_one()
        kind = (self.payload_resolved or {}).get('kind')
        if kind == 'brand_campaign' and self.campaign_id:
            self.campaign_id.sudo().write({'registry_state': 'packet_sent'})
        for manager in self._managers():
            self.activity_schedule(
                'connect_provisioning.mail_activity_portal_step', user_id=manager.id,
                summary=_('Complete the registration in the provider portal and record the result'))
        return {'ok': True, 'final': False, 'state': 'packet_sent',
                'detail': _('The packet is ready for the provider portal. Record the result when it answers.')}

    # ------------------------------------------------------------------
    # submit
    # ------------------------------------------------------------------

    def _is_ready(self):
        """Earlier steps are done, and an attach waits until the campaign is approved."""
        self.ensure_one()
        if any(step.state != 'done' for step in self._previous_steps()):
            return False
        if self.action == 'attach' and self.campaign_id:
            allowed = ['approved'] + (['in_review'] if self.carrier == 'voicetel' else [])
            return self.campaign_id.registry_state in allowed
        if self.action == 'campaign_submit' and self.campaign_id:
            return self.campaign_id.brand_id.registry_state in VERIFIED_STATES
        return True

    def _send_back(self, message):
        self.sudo().write({'state': 'review', 'error_code': 'sent_back', 'error_detail': message[:500]})
        self.sudo().message_post(body=_('Sent back to review. %s', message))

    @api.model
    def _cron_submit(self):
        self = self.sudo()
        sent = True
        passes = 0
        while sent and passes < 10:
            passes += 1
            sent = False
            queued = self.search([('state', '=', 'queued')], order='approved_at, sequence, id').ids
            self.env['ir.cron']._commit_progress(remaining=len(queued))
            for request_id in queued:
                if self._submit_one(request_id):
                    sent = True
                self.env['ir.cron']._commit_progress(1)

    @api.model
    def _submit_one(self, request_id):
        """Claim one confirmed request and make its single call. True when a call was made."""
        cr = self.env.cr
        cr.execute(
            "SELECT id FROM connect_provisioning_request WHERE id = %s AND state = 'queued' "
            "FOR UPDATE SKIP LOCKED", [request_id])
        if not cr.fetchone():
            return False
        request = self.sudo().browse(request_id)
        if not request._is_ready():
            return False
        failures = []
        engine.evaluate(request._gate_subjects(), strict=request.action in ('campaign_submit', 'attach'))
        for subject in request._gate_subjects():
            for finding in self.env['connect.provisioning.finding'].sudo().search([
                    ('res_model', '=', subject._name), ('res_id', '=', subject.id), ('state', '=', 'open')]):
                failures.append('%s: %s' % (finding.rule_code, finding.message))
        if failures:
            request._send_back('\n'.join(failures))
            return False
        cr.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                   ['connect_provisioning_cap:%s' % request.company_id.id])
        cap = request._cap_failure()
        if cap:
            request._send_back('NR-05: %s' % cap)
            return False
        request._assign_key()
        request.sudo().write({'state': 'in_flight', 'submitted_at': fields.Datetime.now(),
                       'error_code': False, 'error_detail': False})
        self.env['ir.cron']._commit_progress()
        try:
            with cr.savepoint():
                result = request._dispatch()
        except Exception:  # noqa: BLE001 - whatever the adapter raised, the call may have been sent
            _logger.exception('Provisioning request %s raised during its carrier call', request_id)
            request = self.sudo().browse(request_id)
            result = {'ok': False, 'error_code': 'outcome_unknown',
                      'detail': 'The carrier call raised an error; whether it was received is unknown.'}
        request._record_result(_normalise_result(result))
        return True

    def _dispatch(self):
        """The one call this request makes."""
        self.ensure_one()
        if self.action == 'packet':
            return self._run_packet()
        adapter = self._adapter(self.carrier)
        company_id = self.company_id.id
        if self.action == 'assign':
            return self._run_assign(adapter)
        capabilities = adapter.capabilities(company_id) or {}
        if self.action in ('attach', 'detach') and not capabilities.get('attach'):
            return {'ok': True, 'final': True, 'state': 'done',
                    'detail': _('Recorded here; this carrier has no attach step.')}
        if self.action == 'order' and capabilities.get('sync'):
            synced = _normalise_result(adapter.sync(company_id))
            if not synced['ok']:
                return dict(synced, retryable=True)
        result = _normalise_result(
            adapter.execute(company_id, self.action, self.payload_resolved or {}, self.request_key))
        if self.action == 'order' and result['ok'] and not result['final'] and not capabilities.get('status'):
            # The carrier has nothing to poll: the assign step lands the number from the listing.
            result = dict(result, final=True, state='done')
        return result

    def _run_assign(self, adapter):
        self.ensure_one()
        payload = self.payload_resolved or {}
        company_id = self.company_id.id
        order = self._previous_steps().filtered(lambda step: step.action == 'order')[-1:]
        before = (order.result or {}).get('before') if order else None
        landed = _normalise_result(adapter.land(company_id, payload.get('e164') or False, before=before))
        if not landed['ok']:
            # A number not listed yet changed nothing, so the step may be tried again.
            return dict(landed, retryable=landed['retryable'] or not landed['final'])
        e164 = (landed['data'] or {}).get('e164') or payload.get('e164')
        agent_id = payload.get('agent_id') or False
        result = _normalise_result(adapter.assign(
            company_id, e164, payload.get('line_kind') or 'direct', payload.get('user_id') or False,
            bool(agent_id), payload.get('extension') or False, agent_id=agent_id))
        if result['ok'] and e164:
            if not self.e164:
                self.sudo().e164 = e164
            if order and not order.e164:
                order.sudo().e164 = e164
            self._share_e164()
        return result

    # ------------------------------------------------------------------
    # results
    # ------------------------------------------------------------------

    def _record_result(self, result):
        """Write what the carrier answered and move the request on."""
        self.ensure_one()
        self = self.sudo()
        now = fields.Datetime.now()
        vals = {
            'carrier_ref': result['carrier_ref'] or self.carrier_ref,
            'carrier_status': result['carrier_status'] or self.carrier_status,
            'result': _redact(result['data'] or {}),
            'retryable': bool(result['retryable']),
        }
        if result['price'] is not None:
            vals['price_charged'] = result['price']
        if result['ok']:
            vals.update(error_code=False, error_detail=False)
            if result['final']:
                vals.update(state='done', done_at=now, next_poll_at=False)
            else:
                vals.update(state='waiting', poll_count=0,
                            next_poll_at=False if self.action == 'packet' else now + timing.poll_delay(0))
        else:
            vals.update(state='failed', error_code=result['error_code'] or 'failed', error_detail=result['detail'])
        self.write(vals)
        self._apply_result(result)
        if result['detail']:
            self.message_post(body=result['detail'])
        if vals.get('state') == 'done':
            self._after_done()

    def _apply_result(self, result):
        """Write the registry id and state a result carries onto the brand and campaign."""
        self.ensure_one()
        self = self.sudo()
        data = result['data'] or {}
        state = result['state']
        now = fields.Datetime.now()
        if self.action in ('brand_submit', 'brand_register') and self.brand_id:
            vals = {'registry_detail': result['detail'], 'last_polled_at': now}
            if state in dict(BRAND_STATES):
                vals['registry_state'] = state
            registry_id = data.get('brand_id') or result['carrier_ref']
            if result['ok'] and registry_id:
                vals['registry_brand_id'] = registry_id
            self.brand_id.write(vals)
        elif self.action in ('campaign_submit', 'campaign_register') and self.campaign_id:
            campaign = self.campaign_id
            vals = {'registry_detail': result['detail']}
            # The network registration reviews a campaign the registry already approved; it does not undo that.
            network_review = (self.action == 'campaign_register' and state == 'in_review'
                              and campaign.registry_state == 'approved')
            if state in dict(CAMPAIGN_STATES) and not network_review:
                vals['registry_state'] = state
                if state == 'rejected' and campaign.registry_state != 'rejected':
                    vals['decline_count'] = campaign.decline_count + 1
                    vals['decline_reasons'] = ((campaign.decline_reasons or '') + '\n' + result['detail']).strip()
            registry_id = data.get('campaign_id') or result['carrier_ref']
            if result['ok'] and registry_id:
                vals['registry_campaign_id'] = registry_id
            campaign.write(vals)
        elif self.action == 'order' and result['ok'] and not self.e164:
            e164 = data.get('e164') or (self._numbers_from_payload(self.payload_resolved or {}) or [False])[0]
            if e164:
                self.e164 = e164

    def _share_e164(self):
        """Give the later steps of the plan the number this step landed on."""
        self.ensure_one()
        later = self._ordered_plan().filtered(
            lambda step: step != self and step.action in ('assign', 'attach', 'detach') and not step.e164
            and step.state not in ('done', 'cancelled'))
        later.sudo().write({'e164': self.e164})

    def _after_done(self):
        """Pass the number on, then project the campaign's texts once an attach or detach is done."""
        self.ensure_one()
        if self.e164 and self.action in ('order', 'packet'):
            self._share_e164()
        if self.action in ('attach', 'detach', 'packet') and self.campaign_id and self.e164:
            detached = [self.e164] if self.action == 'detach' and self.carrier == 'textable' else ()
            self.campaign_id._project_to_textable(detached=detached)

    # ------------------------------------------------------------------
    # poll and stale
    # ------------------------------------------------------------------

    @api.model
    def _cron_poll(self):
        self = self.sudo()
        now = fields.Datetime.now()
        due = self.search(
            [('state', '=', 'waiting'), ('next_poll_at', '<=', now)], order='next_poll_at', limit=POLL_BATCH)
        for request in due.filtered(lambda r: not r.carrier_ref):
            request._fail_without_ref()
        waiting = due.filtered('carrier_ref')
        results = {}
        batched = waiting.filtered(
            lambda r: r.carrier == 'voicetel' and r.action in ('campaign_submit', 'campaign_register'))
        groups = {}
        for request in batched:
            groups.setdefault((request.company_id.id, request.action), []).append(request.id)
        for (company_id, action), request_ids in groups.items():
            requests = self.browse(request_ids)
            refs = sorted(set(requests.mapped('carrier_ref')))
            adapter = self._adapter('voicetel')
            for start in range(0, len(refs), STATUS_MANY_CHUNK):
                chunk = refs[start:start + STATUS_MANY_CHUNK]
                try:
                    answers = adapter.status_many(company_id, action, chunk) or {}
                except Exception:  # noqa: BLE001
                    _logger.exception('Batched status read failed for %s', action)
                    continue
                for request in requests.filtered(lambda r: r.carrier_ref in chunk):
                    results[request.id] = answers.get(request.carrier_ref)
        for request in waiting - batched:
            try:
                results[request.id] = request._adapter(request.carrier).status(
                    request.company_id.id, request.action, request.carrier_ref)
            except Exception:  # noqa: BLE001
                _logger.exception('Status read failed for request %s', request.id)
        any_done = False
        for request in waiting:
            request._record_poll(results.get(request.id))
            any_done = any_done or request.state == 'done'
            self.env['ir.cron']._commit_progress(1)
        if any_done:
            self._trigger_submit()

    def _fail_without_ref(self):
        """A request the carrier accepted without an id cannot be read back: the outcome is unknown."""
        self.ensure_one()
        detail = _(
            'The carrier accepted the call but gave no id to read its status with. '
            'Whether it finished is unknown.')
        self.sudo().write({
            'state': 'failed', 'error_code': 'outcome_unknown', 'error_detail': detail, 'next_poll_at': False})
        self.sudo().message_post(body=detail)

    def _record_poll(self, result):
        """Fold one status answer in: backoff while waiting, done when final, failed when refused."""
        self.ensure_one()
        self = self.sudo()
        count = self.poll_count + 1
        now = fields.Datetime.now()
        if result is None:
            self.write({'poll_count': count, 'next_poll_at': now + timing.poll_delay(count)})
            return
        result = _normalise_result(result)
        vals = {
            'poll_count': count, 'carrier_status': result['carrier_status'] or self.carrier_status,
            'result': _redact(result['data'] or {}) or self.result,
        }
        if not result['ok'] and result['retryable']:
            vals['next_poll_at'] = now + timing.poll_delay(count)
        elif not result['ok']:
            vals.update(state='failed', error_code=result['error_code'] or 'failed',
                        error_detail=result['detail'], next_poll_at=False)
        elif result['final']:
            vals.update(state='done', done_at=now, next_poll_at=False)
        else:
            vals['next_poll_at'] = now + timing.poll_delay(count)
        self.write(vals)
        self._apply_result(result)
        if result['detail']:
            self.message_post(body=result['detail'])
        if vals.get('state') == 'done':
            self.activity_schedule(
                'mail.mail_activity_data_todo', user_id=(self.create_uid or self.env.user).id,
                summary=_('%s is finished', self.name), note=result['detail'] or '')
            self._after_done()

    @api.model
    def _cron_stale(self):
        self = self.sudo()
        cutoff = fields.Datetime.now() - STALE_AFTER
        for request in self.search([('state', '=', 'in_flight'), ('submitted_at', '<', cutoff)]):
            request.write({
                'state': 'failed', 'error_code': 'outcome_unknown',
                'error_detail': _('The call started but no answer was recorded. Whether the carrier received it is unknown.')})
            request.message_post(body=request.error_detail)

    # ------------------------------------------------------------------
    # manual result, recorded from a provider portal
    # ------------------------------------------------------------------

    def _record_manual_result(self, brand_values, campaign_values, e164, note):
        """Record what the provider portal returned, close the portal activity and finish the packet."""
        self.ensure_one()
        self._check_manager()
        self = self.sudo()
        if self.brand_id and brand_values:
            self.brand_id.write(brand_values)
        if self.campaign_id and campaign_values:
            self.campaign_id.write(campaign_values)
        vals = {'state': 'done', 'done_at': fields.Datetime.now(), 'next_poll_at': False,
                'error_code': False, 'error_detail': False}
        if e164:
            vals['e164'] = e164
        self.write(vals)
        self.activity_feedback(['connect_provisioning.mail_activity_portal_step'], feedback=note or '')
        self.message_post(body=note or _('Result recorded from the provider portal.'))
        self._after_done()
        self._trigger_submit()

    def action_open_findings(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'name': _('Findings'),
            'res_model': 'connect.provisioning.finding', 'view_mode': 'list,form',
            'domain': [('id', 'in', self.finding_ids.ids)],
        }

    def action_open_manual_result(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'name': _('Record the portal result'),
            'res_model': 'connect.provisioning.manual.result.wizard', 'view_mode': 'form', 'target': 'new',
            'context': {'default_request_id': self.id},
        }

    # ------------------------------------------------------------------
    # what the wizards ask of a plan
    # ------------------------------------------------------------------

    def _recheck_plan(self, estimate=0.0):
        """Write the expected charge on the steps whose price is unknown, then run the rules again."""
        self._check_plan_owner()
        for request in self._plan().sudo().filtered(lambda r: r.state in PLAN_EDIT_STATES):
            if estimate and request.action in PRICED_ACTIONS and request.price_stated_by == 'unknown':
                request.price_estimate = estimate
            engine.evaluate(request._gate_subjects())

    def _plan_findings(self):
        findings = self.env['connect.provisioning.finding']
        for request in self._plan():
            findings |= request.finding_ids
        return findings

    def _cap_remaining(self):
        """What is left of the monthly cap, or None when no cap is set."""
        self.ensure_one()
        cap = self.company_id.connect_provisioning_monthly_cap
        return cap - self._month_spend() if cap else None

    def action_request_approval(self):
        """Ask the managers to confirm a reviewed plan."""
        for request in self:
            if request.state != 'review':
                raise UserError(_('%s is not in review.', request.name))
            for manager in request._managers():
                request.sudo().activity_schedule(
                    'connect_provisioning.mail_activity_approval', user_id=manager.id,
                    summary=_('Review and confirm %s', request.name))
        return self.action_open_form()

    def action_open_form(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id,
            'view_mode': 'form', 'target': 'current',
        }
