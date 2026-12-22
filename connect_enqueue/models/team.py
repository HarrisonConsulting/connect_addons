# -*- coding: utf-8 -*-
"""connect.team — supervisor scoping unit.

Citation: lean shape modeled after
``/mnt/odoo/19.0/enterprise/helpdesk/models/helpdesk_team.py:19-46``
(name + company_id + sequence + color + member_ids + back-ref). We
deliberately do NOT inherit ``mail.alias.mixin`` / ``rating.parent.mixin``
or carry portal/website/SLA concerns. ``mail.thread`` is included for
membership-change traceability.

write/create/unlink overrides reconcile the derived supervisor groups
(``group_connect_supervisor_scoped`` / ``group_connect_supervisor_unscoped``)
whenever ``supervisor_ids`` shifts. See models/res_users.py for the
recompute helper and data/supervisor_group.xml for the two-group dance
rationale.
"""

from odoo import _, api, fields, models


class ConnectTeam(models.Model):
    _name = 'connect.team'
    _description = 'Connect Team — supervisor scoping unit'
    _inherit = ['mail.thread']
    _order = 'sequence, name'

    name = fields.Char(required=True, translate=True, tracking=True)
    active = fields.Boolean(default=True)
    sequence = fields.Integer(default=10)
    color = fields.Integer(default=0)
    company_id = fields.Many2one(
        'res.company', default=lambda self: self.env.company)
    description = fields.Html(translate=True)

    supervisor_ids = fields.Many2many(
        'res.users',
        'connect_team_supervisor_rel', 'team_id', 'user_id',
        string='Supervisors',
        tracking=True,
        help='Users who supervise this team. Record-rule scoping narrows '
             "tasks/agents/alerts/etc to the supervisor's teams.")
    agent_ids = fields.Many2many(
        'connect.agent',
        'connect_agent_team_rel', 'team_id', 'agent_id',
        string='Agents',
        tracking=True,
        help='Agents assigned to this team. M2M because cross-skilled '
             'agents can belong to multiple teams.')
    queue_ids = fields.One2many(
        'connect.queue', 'team_id', string='Queues')

    # Non-stored member counts for the kanban / form statinfo buttons.
    # Non-stored is intentional — these are cheap O(M2M-relrow) reads
    # and storing would force recompute on every M2M membership change
    # with no offsetting query benefit (kanban already reads the source
    # M2Ms for hover detail).
    agent_count = fields.Integer(
        compute='_compute_member_counts',
        help='Agents currently assigned to this team.')
    queue_count = fields.Integer(
        compute='_compute_member_counts',
        help='Queues owned by this team.')
    supervisor_count = fields.Integer(
        compute='_compute_member_counts',
        help='Supervisors for this team.')

    @api.depends('agent_ids', 'queue_ids', 'supervisor_ids')
    def _compute_member_counts(self):
        for team in self:
            team.agent_count = len(team.agent_ids)
            team.queue_count = len(team.queue_ids)
            team.supervisor_count = len(team.supervisor_ids)

    _name_company_uniq = models.Constraint(
        'UNIQUE(name, company_id)',
        'A team with this name already exists for this company.')

    # ------------------------------------------------------------------
    # Derived supervisor group reconciliation
    # ------------------------------------------------------------------

    def _recompute_supervisors_team_scope(self, prior_users):
        """Reconcile the derived supervisor groups for the union of
        prior + current ``supervisor_ids`` of self.

        ``prior_users`` is the recordset of users that WERE on this
        team before the change (captured pre-write). Without it we
        miss the case where a user was removed: the post-write
        ``self.supervisor_ids`` no longer references them, so they
        wouldn't get demoted out of ``_scoped`` if they have no
        other team.
        """
        affected = (prior_users | self.mapped('supervisor_ids'))
        if affected:
            affected._recompute_team_scope_groups()

    @api.model_create_multi
    def create(self, vals_list):
        teams = super().create(vals_list)
        # New team with supervisor_ids in vals — those users may now
        # have non-empty connect_team_ids. Reconcile derived groups.
        teams._recompute_supervisors_team_scope(
            self.env['res.users'])
        return teams

    def write(self, vals):
        prior_users = self.env['res.users']
        if 'supervisor_ids' in vals:
            # Capture pre-write supervisors so removed users get
            # demoted out of _scoped when they lose their last team.
            prior_users = self.mapped('supervisor_ids')
        res = super().write(vals)
        if 'supervisor_ids' in vals:
            self._recompute_supervisors_team_scope(prior_users)
        return res

    def unlink(self):
        # Capture supervisors of the about-to-be-unlinked teams so
        # their derived-group membership recomputes after deletion.
        prior_users = self.mapped('supervisor_ids')
        res = super().unlink()
        if prior_users:
            prior_users._recompute_team_scope_groups()
        return res

    # ------------------------------------------------------------------
    # Statinfo drill-down actions
    # ------------------------------------------------------------------

    def action_view_supervisors(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Supervisors — %s') % self.name,
            'res_model': 'res.users',
            'view_mode': 'list,form',
            'domain': [('id', 'in', self.supervisor_ids.ids)],
        }

    def action_view_agents(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Agents — %s') % self.name,
            'res_model': 'connect.agent',
            'view_mode': 'list,form,kanban',
            'domain': [('id', 'in', self.agent_ids.ids)],
        }

    def action_view_queues(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Queues — %s') % self.name,
            'res_model': 'connect.queue',
            'view_mode': 'list,form',
            'domain': [('id', 'in', self.queue_ids.ids)],
        }
