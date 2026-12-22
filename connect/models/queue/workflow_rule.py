# -*- coding: utf-8 -*-
"""connect.workflow.rule — single rule with condition + effect.

Each rule belongs to a connect.workflow and has:
  - condition_domain (Odoo domain over connect.task fields + virtual fields)
  - effects: priority_boost, priority_floor/ceiling, additional eligible
    queues (overflow), move_to_queue (interflow), required-skill injection
  - sequence: evaluation order within the workflow
  - terminal: halt evaluation after this rule fires

Validators:
  - condition_domain parses via literal_eval as a list (Odoo domain)
  - additional_eligible_queue_ids must not include the workflow's queues
    (would create overflow loops)
  - move_to_queue_id must not be one of the workflow's queues (interflow
    loop)
  - has_priority_floor + has_priority_ceiling: floor <= ceiling when both set
  - is_global=True workflows must NOT have move_to_queue_id

Domain evaluation precedent:
  - core uses recordset.filtered_domain(literal_eval(domain_str))
    (e.g. /mnt/odoo/19.0/odoo/addons/event_crm/models/event_lead_rule.py:219)
  - virtual fields (wait_seconds, caller_is_vip, etc.) are pre-substituted
    into TRUE_LEAF/FALSE_LEAF before invoking filtered_domain so the core
    domain machinery only ever sees real model fields it understands.
"""

import logging
from ast import literal_eval

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

# Inline TRUE_LEAF/FALSE_LEAF instead of importing from odoo.osv.expression.
# odoo.osv emits a DeprecationWarning on import in Odoo 19. The leaves are
# stable literal tuples identical to _TRUE_LEAF/_FALSE_LEAF in odoo.orm.domains.
# Inlining drops the deprecated import.
TRUE_LEAF = (1, '=', 1)
FALSE_LEAF = (0, '=', 1)

_logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Per-operator comparison used to evaluate a virtual-field leaf into a
# constant TRUE_LEAF/FALSE_LEAF before delegating to filtered_domain.
# ----------------------------------------------------------------------

def _compare(actual, op, val):
    """Return bool(actual <op> val) for the operators a routing domain uses."""
    try:
        if op == '=':
            return actual == val
        if op == '!=':
            return actual != val
        if op == '<':
            if actual is None or val is None:
                return False
            return actual < val
        if op == '<=':
            if actual is None or val is None:
                return False
            return actual <= val
        if op == '>':
            if actual is None or val is None:
                return False
            return actual > val
        if op == '>=':
            if actual is None or val is None:
                return False
            return actual >= val
        if op == 'in':
            return actual in (val or [])
        if op == 'not in':
            return actual not in (val or [])
        if op == 'like':
            return bool(actual) and (str(val) in str(actual))
        if op == 'not like':
            return bool(actual) and (str(val) not in str(actual))
        if op == 'ilike':
            return bool(actual) and (str(val).lower() in str(actual).lower())
        if op == 'not ilike':
            return bool(actual) and (
                str(val).lower() not in str(actual).lower())
        if op == '=?':
            return (not val) or actual == val
    except Exception:
        _logger.exception(
            '[workflow] event=rule_invalid kind=virtual_compare_failed '
            'op=%s', op)
        return False
    _logger.warning(
        '[workflow] event=rule_invalid kind=virtual_unknown_op op=%s', op)
    return False


# Set of synthetic field names the engine overlays on a task. The values
# come from connect.workflow._virtual_field_context() at runtime.
_VIRTUAL_FIELDS = frozenset({
    'wait_seconds',
    'queue_strategy',
    'agent_count_ready',
    'queue_pending_count',
    'caller_is_vip',
    'time_of_day',
    'day_of_week',
    # EWT (Estimated Wait Time, seconds) sourced from
    # connect.queue.ewt_seconds so callback-offer rules can compare
    # against connect.queue.callback_offer_threshold_seconds.
    'ewt_seconds',
})


class ConnectWorkflowRule(models.Model):
    _name = 'connect.workflow.rule'
    _description = 'Connect Workflow Rule'
    _order = 'workflow_id, sequence, id'

    workflow_id = fields.Many2one(
        'connect.workflow', required=True, ondelete='cascade', index=True,
        help='Parent workflow.',
    )
    name = fields.Char(
        required=True, translate=True,
        help='Operator-facing name for this rule.',
    )
    sequence = fields.Integer(
        default=10,
        help='Evaluation order within the workflow (lower first).',
    )
    enabled = fields.Boolean(
        default=True,
        help='Disable to skip without deleting.',
    )
    terminal = fields.Boolean(
        default=False,
        help='If True, halts further rule evaluation after this rule fires.',
    )

    # ------------------------------------------------------------------
    # Condition — Odoo-domain string over connect.task + virtual fields
    # ------------------------------------------------------------------
    condition_domain = fields.Char(
        default='[]',
        help='Odoo domain string evaluated against the task. '
             'Special fields available: wait_seconds, queue_strategy, '
             'agent_count_ready, queue_pending_count, caller_is_vip, '
             'time_of_day, day_of_week.',
    )
    # Pre-parsed cache of `condition_domain` populated on create/write.
    # Eliminates repeated literal_eval calls in the aging cron at scale.
    condition_domain_parsed = fields.Json(
        help='Cached literal_eval result of condition_domain. Populated '
             'on create/write; read by _matches in lieu of parsing the '
             'string per task evaluation.',
    )

    # ------------------------------------------------------------------
    # Effects — composable; null/zero/empty = no effect for that field
    # ------------------------------------------------------------------
    priority_boost = fields.Integer(
        default=0,
        help='Add to effective_priority when the rule matches.',
    )
    additional_eligible_queue_ids = fields.Many2many(
        'connect.queue', 'workflow_rule_extra_queue_rel',
        'rule_id', 'queue_id',
        string='Additional Eligible Queues',
        help='Agents assigned to these queues become eligible for the task '
             'while the rule matches (overflow).',
    )
    move_to_queue_id = fields.Many2one(
        'connect.queue', ondelete='set null',
        string='Move to Queue (Interflow)',
        help='Move task to this queue (interflow). Fires once per task; '
             'the engine sets escalated=True to prevent re-fire loops. '
             'Bridge tasks (is_bridge=True) refuse interflow.',
    )
    # Explicit Boolean toggle so a floor/ceiling of 0 is a legitimate
    # effect. The integer value is only honored when the matching toggle
    # is True; downstream `_apply_effects` checks `has_priority_floor`
    # before applying `set_priority_floor`.
    has_priority_floor = fields.Boolean(
        default=False,
        help='Enable the priority floor effect. The integer value '
             'set_priority_floor applies only when this toggle is True.',
    )
    set_priority_floor = fields.Integer(
        default=0,
        help='Force effective_priority to at least this value when fired '
             '(only when has_priority_floor=True; 0 is a legitimate value).',
    )
    has_priority_ceiling = fields.Boolean(
        default=False,
        help='Enable the priority ceiling effect. The integer value '
             'set_priority_ceiling applies only when this toggle is True.',
    )
    set_priority_ceiling = fields.Integer(
        default=0,
        help='Cap effective_priority at this value when fired '
             '(only when has_priority_ceiling=True; 0 is a legitimate value).',
    )
    require_all_skills = fields.Many2many(
        'connect.skill', 'workflow_rule_required_skill_rel',
        'rule_id', 'skill_id',
        string='Inject Required Skills',
        help='Add required skills to the task at evaluation time '
             '(e.g. tier escalation).',
    )
    # Admins choose the minimum level injected onto task.required_skill rows.
    inject_skill_level = fields.Selection(
        [('1', '1+'), ('2', '2+'), ('3', '3+'),
         ('4', '4+'), ('5', '5')],
        default='3',
        help='Minimum skill level used when injecting require_all_skills '
             'onto the task. Default 3 (senior).',
    )

    description = fields.Text(
        translate=True,
        help='Operator-facing explanation of what this rule does and why.',
    )

    offer_callback = fields.Boolean(
        default=False,
        help='When this rule matches, mark task.callback_offer_eligible=True. '
             'The IVR controller checks the flag after enqueue and branches '
             'into PIN/direct_connect call markup.',
    )

    # ------------------------------------------------------------------
    # Validators — defense-in-depth against rule-engine pathologies
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_condition_domain(domain_str):
        """Best-effort literal_eval; returns [] for any error.

        The constraint validator catches invalid domains at create/write
        time so this fallback path is reached only on legacy rows that
        predate the validator.
        """
        try:
            parsed = literal_eval((domain_str or '[]').strip())
        except Exception:
            return []
        return parsed if isinstance(parsed, list) else []

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if 'condition_domain' in vals:
                vals['condition_domain_parsed'] = (
                    self._parse_condition_domain(vals.get('condition_domain')))
        return super().create(vals_list)

    def write(self, vals):
        if 'condition_domain' in vals:
            vals['condition_domain_parsed'] = (
                self._parse_condition_domain(vals.get('condition_domain')))
        return super().write(vals)

    @api.constrains('condition_domain')
    def _check_condition_domain_parses(self):
        for rule in self:
            domain_str = (rule.condition_domain or '[]').strip()
            try:
                parsed = literal_eval(domain_str)
            except Exception as exc:
                _logger.error(
                    '[workflow] event=rule_invalid rule_id=%s '
                    'reason=domain_parse_failed exc=%s',
                    rule.id, exc)
                raise ValidationError(_(
                    'Rule "%(name)s": condition_domain failed to parse: '
                    '%(exc)s', name=rule.name, exc=exc))
            if not isinstance(parsed, list):
                raise ValidationError(_(
                    'Rule "%(name)s": condition_domain must be a list '
                    '(Odoo domain).', name=rule.name))

    @api.constrains('move_to_queue_id', 'workflow_id')
    def _check_move_to_queue_no_self_reference(self):
        for rule in self:
            if not rule.move_to_queue_id:
                continue
            wf_queues = rule.workflow_id.queue_ids
            if wf_queues and rule.move_to_queue_id in wf_queues:
                _logger.error(
                    '[workflow] event=rule_invalid rule_id=%s '
                    'reason=move_to_queue_self_reference', rule.id)
                raise ValidationError(_(
                    'Rule "%(name)s": move_to_queue_id cannot reference '
                    'a queue served by the same workflow (interflow loop).',
                    name=rule.name))

    @api.constrains('additional_eligible_queue_ids', 'workflow_id')
    def _check_additional_queues_no_self_reference(self):
        for rule in self:
            if not rule.additional_eligible_queue_ids:
                continue
            wf_queues = rule.workflow_id.queue_ids
            overlap = rule.additional_eligible_queue_ids & wf_queues
            if overlap:
                _logger.error(
                    '[workflow] event=rule_invalid rule_id=%s '
                    'reason=additional_queue_self_reference '
                    'queue_ids=%s', rule.id, overlap.ids)
                raise ValidationError(_(
                    'Rule "%(name)s": additional_eligible_queue_ids cannot '
                    'reference queues served by the same workflow '
                    '(overflow loop).', name=rule.name))

    @api.constrains(
        'has_priority_floor', 'has_priority_ceiling',
        'set_priority_floor', 'set_priority_ceiling')
    def _check_floor_le_ceiling(self):
        # 0 is a legitimate value — only validate when both toggles are enabled.
        for rule in self:
            if not (rule.has_priority_floor and rule.has_priority_ceiling):
                continue
            if rule.set_priority_floor > rule.set_priority_ceiling:
                raise ValidationError(_(
                    'Rule "%(name)s": set_priority_floor (%(f)s) must be '
                    '<= set_priority_ceiling (%(c)s).',
                    name=rule.name,
                    f=rule.set_priority_floor,
                    c=rule.set_priority_ceiling))

    @api.constrains('move_to_queue_id', 'workflow_id')
    def _check_global_no_move_to_queue(self):
        for rule in self:
            if rule.move_to_queue_id and rule.workflow_id.is_global:
                _logger.error(
                    '[workflow] event=rule_invalid rule_id=%s '
                    'reason=global_move_to_queue', rule.id)
                raise ValidationError(_(
                    'Rule "%(name)s": global workflows must not declare '
                    'move_to_queue_id (use per-queue workflows for '
                    'escalations).', name=rule.name))

    # ------------------------------------------------------------------
    # Engine helpers — used by connect.workflow._compute_effective_priority
    # ------------------------------------------------------------------

    def _matches(self, task, virtuals):
        """Return True iff this rule's condition matches `task`.

        Strategy:
          1. literal_eval the domain string into a Python domain list.
          2. Walk leaves and substitute virtual-field leaves with
             TRUE_LEAF / FALSE_LEAF. Prefix operators ('&','|','!') and
             real-field leaves are passed through untouched.
          3. Delegate the AND/OR/NOT semantics to recordset.filtered_domain
             — the canonical Odoo domain evaluator.

        On a malformed domain (parse error, leaf-arity mismatch) we log
        and return False — routing fails CLOSED, never silently True.
        Precedent: filtered_domain raises on bad domains; we trap and
        log here so a single broken rule does not abort the engine.
        """
        self.ensure_one()
        if not self.enabled:
            return False
        # Prefer the pre-parsed cache; fall back to live literal_eval
        # only when the cache is empty (legacy rows written before this
        # field existed; the back-fill path on next write populates them).
        cached = self.condition_domain_parsed
        if isinstance(cached, list):
            raw = cached
        else:
            domain_str = (self.condition_domain or '[]').strip()
            try:
                raw = literal_eval(domain_str)
            except Exception:
                _logger.exception(
                    '[workflow] event=rule_invalid rule_id=%s '
                    'reason=domain_eval_at_runtime', self.id)
                return False
            if not isinstance(raw, list):
                _logger.warning(
                    '[workflow] event=rule_invalid rule_id=%s '
                    'reason=domain_not_list', self.id)
                return False
        if not raw:
            return True
        rewritten = []
        for item in raw:
            if isinstance(item, (tuple, list)) and len(item) == 3:
                field, op, val = item
                if field in _VIRTUAL_FIELDS:
                    actual = virtuals.get(field)
                    matched = _compare(actual, op, val)
                    rewritten.append(TRUE_LEAF if matched else FALSE_LEAF)
                    continue
                # Pass real-field leaves untouched to filtered_domain.
                rewritten.append(item)
            else:
                # Operator token ('&', '|', '!') or a malformed leaf —
                # pass through; filtered_domain will raise on bad shape.
                rewritten.append(item)
        try:
            matched_set = task.filtered_domain(rewritten)
        except Exception:
            _logger.exception(
                '[workflow] event=rule_invalid rule_id=%s '
                'reason=filtered_domain_raised', self.id)
            return False
        return bool(matched_set)
