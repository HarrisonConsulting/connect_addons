# -*- coding: utf-8 -*-
"""res.users mirror — connect_team_ids compute + derived supervisor
group reconciliation.

Exposes the inverse of ``connect.team.supervisor_ids`` as a computed M2M
on ``res.users`` so record rules can write domains like
``('team_id', 'in', user.connect_team_ids.ids + [False])``
without materializing a stored relation table. Always reads via ``sudo()``
so the rule eval succeeds regardless of who is logged in.

Auto-manages membership for the two derived supervisor groups
(``group_connect_supervisor_scoped`` and
``group_connect_supervisor_unscoped``). The split is gated by the
``connect_enqueue.team_scope.fallback_mode`` ir.config_parameter
(``'open'`` default vs ``'closed'`` failsafe) and the user's
``connect_team_ids`` membership. See data/supervisor_group.xml for the
rationale (two-group dance).
"""

from odoo import Command, api, fields, models


class ResUsers(models.Model):
    _inherit = 'res.users'

    connect_team_ids = fields.Many2many(
        'connect.team',
        compute='_compute_connect_team_ids',
        search='_search_connect_team_ids',
        help='Teams where this user is in supervisor_ids. '
             'Computed mirror used by record rules. '
             'Always reads via sudo() so the rule eval works '
             'regardless of who is logged in.')

    @api.depends_context('uid')
    def _compute_connect_team_ids(self):
        Team = self.env['connect.team'].sudo()
        for user in self:
            user.connect_team_ids = Team.search(
                [('supervisor_ids', 'in', [user.id])])

    def _search_connect_team_ids(self, operator, value):
        return [('id', 'in', self.env['connect.team'].sudo()._search(
            [('supervisor_ids', operator, value)]))]

    # ------------------------------------------------------------------
    # Derived supervisor group reconciliation
    # ------------------------------------------------------------------

    def _recompute_team_scope_groups(self):
        """Place each supervisor user in exactly one of:

        - ``group_connect_supervisor_scoped``   if connect_team_ids
          is non-empty OR fallback_mode='closed'
        - ``group_connect_supervisor_unscoped`` if connect_team_ids
          is empty AND fallback_mode='open'

        Closed-mode + empty teams stays in ``_scoped`` because the
        scoped rule's ``+ [False]`` clause then resolves to
        ``team_id IN (False)`` — i.e. NULL-team rows ONLY (D7
        record-side fallback). Without this, the user would land in
        NEITHER derived group and rule eval would fall through to
        whatever rules ``group_connect_user`` carries (incoherent: no
        narrowing on ``connect.queue``, self-only on
        ``connect.task``, etc.).

        Non-supervisors are removed from both derived groups so a
        former supervisor doesn't keep stale membership.

        Idempotent — safe to call repeatedly. Called from ``write()``
        when ``group_ids`` is touched, and from ``connect.team.write``
        when ``supervisor_ids`` is touched.
        """
        scoped = self.env.ref(
            'connect_enqueue.group_connect_supervisor_scoped',
            raise_if_not_found=False)
        unscoped = self.env.ref(
            'connect_enqueue.group_connect_supervisor_unscoped',
            raise_if_not_found=False)
        supervisor = self.env.ref(
            'connect_enqueue.group_connect_supervisor',
            raise_if_not_found=False)
        if not (scoped and unscoped and supervisor):
            # Module not fully installed yet (pre-migrate phase or
            # partial upgrade) — bail rather than crash.
            return
        fallback_mode = self.env['ir.config_parameter'].sudo().get_param(
            'connect_enqueue.team_scope.fallback_mode', 'open')
        # connect_team_ids is a search-backed compute with no field
        # dependency, so the ORM never invalidates it. A supervisor_ids
        # change made earlier in this transaction would otherwise read
        # back as the pre-change team set and derive the wrong group.
        self.invalidate_recordset(['connect_team_ids'])
        for user in self:
            # Use all_group_ids so direct supervisor membership is
            # detected even if it ever flows in via implied_ids.
            # Precedent: /mnt/odoo/19.0/odoo/odoo/addons/base/models/
            #            res_users.py:257-259 (group_ids vs
            #            all_group_ids).
            is_supervisor = supervisor in user.all_group_ids
            in_scoped = scoped in user.group_ids
            in_unscoped = unscoped in user.group_ids
            if not is_supervisor:
                target_scoped = False
                target_unscoped = False
            else:
                has_teams = bool(user.connect_team_ids)
                # Closed-mode empty-team supervisor stays in _scoped
                # so the rule's `+ [False]` clause filters down to
                # NULL-team-only rows (closed-mode record-side fallback).
                target_scoped = has_teams or fallback_mode == 'closed'
                target_unscoped = (
                    (not has_teams) and fallback_mode == 'open')
            if in_scoped != target_scoped:
                if target_scoped:
                    user.sudo().write({
                        'group_ids': [Command.link(scoped.id)]})
                else:
                    user.sudo().write({
                        'group_ids': [Command.unlink(scoped.id)]})
            if in_unscoped != target_unscoped:
                if target_unscoped:
                    user.sudo().write({
                        'group_ids': [Command.link(unscoped.id)]})
                else:
                    user.sudo().write({
                        'group_ids': [Command.unlink(unscoped.id)]})

    def write(self, vals):
        res = super().write(vals)
        # Recompute derived groups when supervisor membership
        # toggles. Connect-team membership lives on
        # connect.team.supervisor_ids, so changes there trigger via
        # the connect.team.write override.
        if 'group_ids' in vals:
            # Avoid infinite recursion: _recompute_team_scope_groups
            # itself writes to group_ids. We guard via a context
            # flag.
            if not self.env.context.get(
                    'connect_enqueue_skip_team_scope_recompute'):
                self.with_context(
                    connect_enqueue_skip_team_scope_recompute=True
                )._recompute_team_scope_groups()
        return res
