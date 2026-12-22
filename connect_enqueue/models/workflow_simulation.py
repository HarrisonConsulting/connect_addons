# -*- coding: utf-8 -*-
"""connect.workflow.simulation — TransientModel wizard for the Simulate
button on a workflow form.

The wizard runs the engine against a target task (or against a synthetic
virtual-field overlay so admins can test rules without real tasks per
and renders the rule trace as a sortable list view backed by
a TransientModel `connect.workflow.simulation.trace.line`.

Precedent:
  - TransientModel wizard pattern follows core
    /mnt/odoo/19.0/odoo/addons/crm/wizard/crm_lead2opportunity_partner.py
  - One2many over a TransientModel rendered as <list editable="bottom">
    follows the same pattern as core wizard child rows.
  - Command.set replaces (6,0,[...]) per Odoo 19 idiom (Project CLAUDE.md).
"""

import logging

from odoo import Command, _, api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class ConnectWorkflowSimulationTraceLine(models.TransientModel):
    """Render-only row for the simulation wizard's Trace list.

    Replaces the previous JSON-blob `trace_json` text field to give
    operators sortable/filterable rule names + cumulative priority.
    """
    _name = 'connect.workflow.simulation.trace.line'
    _description = 'Workflow Simulation Trace Line'
    _order = 'sequence, id'

    simulation_id = fields.Many2one(
        'connect.workflow.simulation', required=True, ondelete='cascade',
        index=True)
    sequence = fields.Integer(default=10)
    rule_id = fields.Many2one('connect.workflow.rule', readonly=True)
    rule_name = fields.Char(readonly=True)
    workflow_name = fields.Char(readonly=True)
    priority_before = fields.Integer(readonly=True)
    priority_after = fields.Integer(readonly=True)
    effect_delta = fields.Integer(readonly=True)
    terminal = fields.Boolean(readonly=True)
    matched_at = fields.Char(readonly=True)


class ConnectWorkflowSimulation(models.TransientModel):
    _name = 'connect.workflow.simulation'
    _description = 'Connect Workflow Simulation Wizard'

    workflow_id = fields.Many2one(
        'connect.workflow', required=True, ondelete='cascade',
        help='Workflow to simulate. Defaults to the workflow the wizard '
             'was opened from.',
    )
    task_id = fields.Many2one(
        'connect.task', ondelete='cascade',
        help='Task to evaluate. Defaults to a recent pending task on a '
             'queue served by this workflow.',
    )
    final_priority = fields.Integer(readonly=True)
    trace_line_ids = fields.One2many(
        'connect.workflow.simulation.trace.line', 'simulation_id',
        string='Trace',
        help='Per-rule + aging contribution lines.',
    )
    move_to_queue_id = fields.Many2one(
        'connect.queue', readonly=True, string='Would Move To',
    )
    additional_queue_ids = fields.Many2many(
        'connect.queue', 'workflow_sim_extra_queue_rel',
        'sim_id', 'queue_id',
        readonly=True, string='Additional Eligible',
    )
    require_skill_ids = fields.Many2many(
        'connect.skill', 'workflow_sim_skill_rel',
        'sim_id', 'skill_id',
        readonly=True, string='Would Require Skills',
    )

    # ------------------------------------------------------------------
    # Synthetic field overlays — admins test rules without real tasks.
    # ------------------------------------------------------------------
    synthetic_mode = fields.Boolean(
        default=False,
        help='If set, override the real task virtual-field values with '
             'the synthetic_* fields below. Lets admins test rules under '
             'arbitrary conditions (e.g. caller_is_vip + wait_seconds=600).',
    )
    synthetic_wait_seconds = fields.Integer(
        default=0,
        help='Synthetic wait_seconds value injected when synthetic_mode=True.',
    )
    synthetic_caller_is_vip = fields.Boolean(
        default=False,
        help='Synthetic caller_is_vip value injected when synthetic_mode=True.',
    )
    synthetic_time_of_day = fields.Integer(
        default=12,
        help='Synthetic time_of_day (0-23). synthetic_mode=True only.',
    )
    synthetic_day_of_week = fields.Integer(
        default=2,
        help='Synthetic day_of_week (0=Mon..6=Sun). synthetic_mode=True only.',
    )
    synthetic_queue_pending_count = fields.Integer(
        default=0,
        help='Synthetic queue_pending_count. synthetic_mode=True only.',
    )
    synthetic_agent_count_ready = fields.Integer(
        default=0,
        help='Synthetic agent_count_ready. synthetic_mode=True only.',
    )

    @api.model
    def default_get(self, fields_list):
        vals = super().default_get(fields_list)
        wf_id = vals.get('workflow_id') or self.env.context.get(
            'default_workflow_id')
        if wf_id:
            wf = self.env['connect.workflow'].browse(wf_id)
            queue_ids = wf.queue_ids.ids if wf.exists() else []
            domain = [('state', '=', 'pending')]
            if queue_ids:
                domain.append(('queue_id', 'in', queue_ids))
            recent = self.env['connect.task'].search(
                domain, order='entered_at desc', limit=1)
            if recent:
                vals.setdefault('task_id', recent.id)
        return vals

    def _build_synthetic_virtuals(self):
        """Compose the virtual-field overlay used when synthetic_mode=True.

        Falls back to the engine's default overlay for any field not
        explicitly synthesised (queue_strategy is read from the task's
        queue regardless).
        """
        self.ensure_one()
        queue_strategy = (
            self.task_id.queue_id.strategy if self.task_id and self.task_id.queue_id
            else False)
        return {
            'wait_seconds': int(self.synthetic_wait_seconds or 0),
            'queue_strategy': queue_strategy,
            'agent_count_ready': int(self.synthetic_agent_count_ready or 0),
            'queue_pending_count': int(
                self.synthetic_queue_pending_count or 0),
            'caller_is_vip': bool(self.synthetic_caller_is_vip),
            'time_of_day': int(self.synthetic_time_of_day or 0),
            'day_of_week': int(self.synthetic_day_of_week or 0),
        }

    def action_run(self):
        """Run the simulation against `task_id` and refresh the form."""
        self.ensure_one()
        if not self.task_id:
            raise ValidationError(_('Pick a task to simulate.'))
        if not self.workflow_id:
            raise ValidationError(_('Pick a workflow to simulate.'))
        # Pass the synthetic overlay when synthetic_mode=True.
        virtuals_override = (
            self._build_synthetic_virtuals() if self.synthetic_mode else None)
        result = self.workflow_id.simulate(
            self.task_id.id, virtuals_override=virtuals_override)
        fx = result.get('fx', {})
        # Render the trace into typed rows so operators can sort and
        # filter by rule name + cumulative priority.
        trace = result.get('trace', []) or []
        line_commands = [Command.clear()]
        for idx, entry in enumerate(trace):
            line_commands.append(Command.create({
                'sequence': (idx + 1) * 10,
                'rule_id': (entry.get('rule_id')
                            if entry.get('rule_id') else False),
                'rule_name': entry.get('rule_name') or '',
                'workflow_name': entry.get('workflow_name') or '',
                'priority_before': entry.get('priority_before') or 0,
                'priority_after': entry.get('priority_after') or 0,
                'effect_delta': entry.get('effect_delta') or 0,
                'terminal': bool(entry.get('terminal')),
                'matched_at': entry.get('matched_at') or '',
            }))
        # Command.set replaces (6,0,[...]) raw tuple form.
        self.write({
            'final_priority': result.get('priority', 0),
            'trace_line_ids': line_commands,
            'move_to_queue_id': fx.get('move_to_queue_id') or False,
            'additional_queue_ids': [
                Command.set(fx.get('additional_eligible_queue_ids') or [])],
            'require_skill_ids': [
                Command.set(fx.get('require_skill_ids') or [])],
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'connect.workflow.simulation',
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }
