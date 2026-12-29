# -*- coding: utf-8 -*-
"""Team-scoping record rule matrix tests.

Per-model assertions: a supervisor with team_ids={A} sees only rows
whose team intersects {A}; an admin sees everything; an empty-team
supervisor with fallback_mode='open' sees everything; an empty-team
supervisor with fallback_mode='closed' sees only NULL-team rows.

Fixture:
  - 4 real teams: sales, support, retention, billing, plus the seeded
    Unassigned (5 total).
  - One supervisor user per real team (we use 1, not 3, since the
    rules don't differ by count — collapsing the fixture cuts setup
    cost without losing coverage). One cross-skill supervisor in
    {sales, billing}. One empty-team supervisor.
  - One admin user.
  - Single-team agents per real team + one cross-skill agent in
    {sales, billing}.
  - One queue per team. One pending task per queue.
  - One escalated task: queue moved retention -> billing,
    original_team_id stays retention.

Pattern: ``Model.with_user(supervisor).search([])`` and assert id-
set membership. Precedent: ``tests/test_171_smes.py:134-140``.
"""

from datetime import timedelta

from odoo import Command, fields
from odoo.tests import new_test_user, TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestTeamScoping(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        # Default fallback mode is 'open' — explicit set so the test
        # is hermetic against tenant-side overrides.
        cls.env['ir.config_parameter'].sudo().set_param(
            'connect.queue.team_scope.fallback_mode', 'open')

        cls.user_group = cls.env.ref('connect.group_user')
        cls.admin_group = cls.env.ref('connect.group_admin')
        cls.sup_group = cls.env.ref(
            'connect.group_connect_supervisor')
        cls.scoped_group = cls.env.ref(
            'connect.group_connect_supervisor_scoped')
        cls.unscoped_group = cls.env.ref(
            'connect.group_connect_supervisor_unscoped')
        cls.team_unassigned = cls.env.ref(
            'connect.team_unassigned')

        Team = cls.env['connect.team'].sudo()
        cls.team_sales = Team.create({'name': 'TS Sales'})
        cls.team_support = Team.create({'name': 'TS Support'})
        cls.team_retention = Team.create({'name': 'TS Retention'})
        cls.team_billing = Team.create({'name': 'TS Billing'})
        cls.real_teams = (
            cls.team_sales | cls.team_support
            | cls.team_retention | cls.team_billing
        )

        cls.admin_user = cls._mk_user(
            'ts_admin', groups=cls.admin_group)
        cls.sup_sales = cls._mk_user('ts_sup_sales')
        cls.sup_support = cls._mk_user('ts_sup_support')
        cls.sup_retention = cls._mk_user('ts_sup_retention')
        cls.sup_billing = cls._mk_user('ts_sup_billing')
        cls.sup_cross = cls._mk_user('ts_sup_cross')
        cls.sup_empty = cls._mk_user('ts_sup_empty')

        # Make them supervisors. Scope-group reconcile fires on group_ids
        # write; supervisor_ids assignment below puts the right team
        # set on each.
        for u in (cls.sup_sales, cls.sup_support, cls.sup_retention,
                  cls.sup_billing, cls.sup_cross, cls.sup_empty):
            u.sudo().write({'group_ids': [Command.link(cls.sup_group.id)]})

        # Assign supervisors to teams (this triggers
        # connect.team.write -> _recompute_team_scope_groups).
        cls.team_sales.sudo().write({
            'supervisor_ids': [Command.link(cls.sup_sales.id),
                               Command.link(cls.sup_cross.id)]})
        cls.team_support.sudo().write({
            'supervisor_ids': [Command.link(cls.sup_support.id)]})
        cls.team_retention.sudo().write({
            'supervisor_ids': [Command.link(cls.sup_retention.id)]})
        cls.team_billing.sudo().write({
            'supervisor_ids': [Command.link(cls.sup_billing.id),
                               Command.link(cls.sup_cross.id)]})
        # sup_empty intentionally has no team.

        # Build agents — one per real team, plus one cross-skill in
        # {sales, billing}. agent.create defaults team_ids to
        # Unassigned, so we override with team_ids vals at create.
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'TS Domain', 'subdomain': 'tsdom'})
        cls.agent_sales = cls._mk_agent(
            'ts_ag_sales', teams=[cls.team_sales])
        cls.agent_support = cls._mk_agent(
            'ts_ag_support', teams=[cls.team_support])
        cls.agent_retention = cls._mk_agent(
            'ts_ag_retention', teams=[cls.team_retention])
        cls.agent_billing = cls._mk_agent(
            'ts_ag_billing', teams=[cls.team_billing])
        cls.agent_cross = cls._mk_agent(
            'ts_ag_cross', teams=[cls.team_sales, cls.team_billing])

        # Queues + tasks per team.
        Queue = cls.env['connect.queue'].sudo()
        cls.q_sales = Queue.create({
            'name': 'TS Q Sales', 'team_id': cls.team_sales.id})
        cls.q_support = Queue.create({
            'name': 'TS Q Support', 'team_id': cls.team_support.id})
        cls.q_retention = Queue.create({
            'name': 'TS Q Retention', 'team_id': cls.team_retention.id})
        cls.q_billing = Queue.create({
            'name': 'TS Q Billing', 'team_id': cls.team_billing.id})
        cls.q_no_team = Queue.create({
            'name': 'TS Q NoTeam', 'team_id': False})

        Task = cls.env['connect.task'].sudo()
        cls.task_sales = Task.create({
            'queue_id': cls.q_sales.id, 'caller_sid': 'TS_S_001'})
        cls.task_support = Task.create({
            'queue_id': cls.q_support.id, 'caller_sid': 'TS_SU_001'})
        cls.task_retention = Task.create({
            'queue_id': cls.q_retention.id, 'caller_sid': 'TS_R_001'})
        cls.task_billing = Task.create({
            'queue_id': cls.q_billing.id, 'caller_sid': 'TS_B_001'})

        # Escalated task: born on retention, queue then moved to
        # billing. team_id (related) follows the queue; original_team_id
        # is immutable post-create.
        cls.task_escalated = Task.create({
            'queue_id': cls.q_retention.id,
            'caller_sid': 'TS_E_001',
        })
        # Move the queue: bypass the I1 trigger (entered_at
        # immutable) which doesn't apply to queue_id; the related
        # team_id auto-recomputes.
        cls.task_escalated.sudo().write({
            'queue_id': cls.q_billing.id,
            'escalated': True,
        })

    # ----- helpers ---------------------------------------------------

    @classmethod
    def _mk_user(cls, login, groups=None):
        u = cls.env['res.users'].with_context(
            no_reset_password=True).create({
                'name': login,
                'login': f'{login}@ts.local',
                'group_ids': [Command.link(cls.user_group.id)],
            })
        if groups:
            u.sudo().write({'group_ids': [Command.link(groups.id)]})
        return u

    @classmethod
    def _mk_agent(cls, login, teams):
        u = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + login.replace('_', '')).id,
            'username': login.replace('_', ''),
            'domain': cls.domain.id,
            'sip_enabled': False,
            'client_enabled': True,
        })
        team_cmds = [Command.set([t.id for t in teams])]
        return cls.env['connect.agent'].create({
            'connect_user_id': u.id,
            'team_ids': team_cmds,
        })

    def _flip_fallback(self, mode):
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.queue.team_scope.fallback_mode', mode)
        # Recompute derived groups so the toggle takes effect.
        sup_users = self.env['res.users'].search(
            [('group_ids', '=', self.sup_group.id)])
        sup_users._recompute_team_scope_groups()

    # =================================================================
    # Group-membership reconciliation
    # =================================================================

    def test_supervisor_with_team_lands_in_scoped_group(self):
        self.assertIn(self.scoped_group, self.sup_sales.group_ids)
        self.assertNotIn(self.unscoped_group, self.sup_sales.group_ids)

    def test_empty_team_supervisor_open_lands_in_unscoped(self):
        self.assertIn(self.unscoped_group, self.sup_empty.group_ids)
        self.assertNotIn(self.scoped_group, self.sup_empty.group_ids)

    def test_empty_team_supervisor_closed_stays_in_scoped(self):
        # Closed-mode empty-team supervisors stay in _scoped so the
        # rule's `+ [False]` clause limits them to NULL-team-only
        # rows — the `+ [False]` clause limits them to NULL-team-only
        # rows (record-side fallback for empty-team closed-mode supervisors).
        # The earlier "lands in neither" wording was a bug — they would
        # have lost ALL access to scoped models.
        self._flip_fallback('closed')
        self.sup_empty.invalidate_recordset(['group_ids'])
        self.assertIn(self.scoped_group, self.sup_empty.group_ids)
        self.assertNotIn(self.unscoped_group, self.sup_empty.group_ids)
        self._flip_fallback('open')

    def test_team_membership_change_recomputes_derived_groups(self):
        # Empty supervisor joins a team — should flip unscoped -> scoped.
        self.team_support.sudo().write({
            'supervisor_ids': [Command.link(self.sup_empty.id)]})
        self.sup_empty.invalidate_recordset(['group_ids'])
        self.assertIn(self.scoped_group, self.sup_empty.group_ids)
        self.assertNotIn(self.unscoped_group, self.sup_empty.group_ids)
        # Cleanup so other tests still see sup_empty as empty.
        self.team_support.sudo().write({
            'supervisor_ids': [Command.unlink(self.sup_empty.id)]})

    def test_team_unlink_demotes_lone_supervisor(self):
        # Lone-team supervisor becomes empty when their team unlinks.
        Team = self.env['connect.team'].sudo()
        solo = Team.create({'name': 'TS Solo'})
        u = self._mk_user('ts_sup_solo')
        u.sudo().write({'group_ids': [Command.link(self.sup_group.id)]})
        solo.write({'supervisor_ids': [Command.link(u.id)]})
        u.invalidate_recordset(['group_ids', 'connect_team_ids'])
        self.assertIn(self.scoped_group, u.group_ids)
        solo.unlink()
        u.invalidate_recordset(['group_ids', 'connect_team_ids'])
        # Now empty — landed in unscoped (default open mode).
        self.assertNotIn(self.scoped_group, u.group_ids)
        self.assertIn(self.unscoped_group, u.group_ids)

    # =================================================================
    # connect.queue rule matrix
    # =================================================================

    def test_supervisor_sees_only_team_queues(self):
        Q = self.env['connect.queue']
        seen = Q.with_user(self.sup_sales).search([])
        self.assertIn(self.q_sales, seen)
        self.assertNotIn(self.q_support, seen)
        self.assertNotIn(self.q_retention, seen)
        self.assertNotIn(self.q_billing, seen)

    def test_cross_team_supervisor_sees_union_of_queues(self):
        Q = self.env['connect.queue']
        seen = Q.with_user(self.sup_cross).search([])
        self.assertIn(self.q_sales, seen)
        self.assertIn(self.q_billing, seen)
        self.assertNotIn(self.q_support, seen)
        self.assertNotIn(self.q_retention, seen)

    def test_null_team_queue_visible_to_all_supervisors(self):
        # The trailing `+ [False]` in the scoped rule lets every
        # scoped supervisor see queues with team_id IS NULL.
        Q = self.env['connect.queue']
        seen = Q.with_user(self.sup_sales).search([])
        self.assertIn(self.q_no_team, seen)

    def test_admin_sees_every_queue(self):
        Q = self.env['connect.queue']
        seen = Q.with_user(self.admin_user).search([])
        for q in (self.q_sales, self.q_support, self.q_retention,
                  self.q_billing, self.q_no_team):
            self.assertIn(q, seen)

    def test_empty_team_supervisor_open_sees_all_queues(self):
        Q = self.env['connect.queue']
        seen = Q.with_user(self.sup_empty).search([])
        for q in (self.q_sales, self.q_support, self.q_retention,
                  self.q_billing, self.q_no_team):
            self.assertIn(q, seen)

    def test_empty_team_supervisor_closed_sees_only_null_team_queues(self):
        # Closed mode: empty-team supervisor stays in _scoped, so
        # the scoped rule's `+ [False]` fallback evaluates to
        # ('team_id', 'in', [False]) — i.e. team_id IS NULL ONLY.
        # The Unassigned-team queue is visible (queue.team_id refers
        # to the seeded team, not NULL); only queues whose team_id
        # column is genuinely NULL are visible. The fixture seeds
        # q_no_team with team_id=False so it is the one visible row.
        self._flip_fallback('closed')
        try:
            self.sup_empty.invalidate_recordset(['group_ids'])
            self.assertIn(self.scoped_group, self.sup_empty.group_ids)
            Q = self.env['connect.queue']
            seen = Q.with_user(self.sup_empty).search([])
            self.assertIn(self.q_no_team, seen)
            for q in (self.q_sales, self.q_support, self.q_retention,
                      self.q_billing):
                self.assertNotIn(q, seen)
        finally:
            self._flip_fallback('open')

    # =================================================================
    # connect.task rule matrix (D6 cross-team escalation)
    # =================================================================

    def test_supervisor_sees_only_team_tasks(self):
        T = self.env['connect.task']
        seen_ids = T.with_user(self.sup_sales).search([]).ids
        self.assertIn(self.task_sales.id, seen_ids)
        self.assertNotIn(self.task_support.id, seen_ids)
        self.assertNotIn(self.task_retention.id, seen_ids)

    def test_admin_sees_every_task(self):
        T = self.env['connect.task']
        seen_ids = T.with_user(self.admin_user).search([]).ids
        for t in (self.task_sales, self.task_support, self.task_retention,
                  self.task_billing, self.task_escalated):
            self.assertIn(t.id, seen_ids)

    def test_escalated_task_visible_to_origin_supervisor(self):
        # Original_team_id snapshot keeps the originating
        # supervisor in the visibility set.
        T = self.env['connect.task']
        seen_ids = T.with_user(self.sup_retention).search([]).ids
        self.assertIn(self.task_escalated.id, seen_ids)

    def test_escalated_task_visible_to_destination_supervisor(self):
        T = self.env['connect.task']
        seen_ids = T.with_user(self.sup_billing).search([]).ids
        self.assertIn(self.task_escalated.id, seen_ids)

    def test_escalated_task_invisible_to_unrelated_supervisor(self):
        T = self.env['connect.task']
        seen_ids = T.with_user(self.sup_support).search([]).ids
        self.assertNotIn(self.task_escalated.id, seen_ids)

    def test_empty_team_supervisor_open_sees_all_tasks(self):
        T = self.env['connect.task']
        seen_ids = T.with_user(self.sup_empty).search([]).ids
        for t in (self.task_sales, self.task_support, self.task_retention,
                  self.task_billing, self.task_escalated):
            self.assertIn(t.id, seen_ids)

    def test_empty_team_supervisor_closed_sees_only_null_team_tasks(self):
        # Closed mode: empty-team supervisor stays in _scoped. Scoped
        # rule's `+ [False]`
        # OR-clause covers BOTH team_id and original_team_id paths,
        # so visibility = tasks where team_id IS NULL OR
        # original_team_id IS NULL. With every fixture task created
        # under a real team, sup_empty sees nothing (correct: the
        # closed-mode failsafe means "only Unassigned-team rows").
        self._flip_fallback('closed')
        try:
            T = self.env['connect.task']
            seen_ids = T.with_user(self.sup_empty).search([]).ids
            self.assertEqual(seen_ids, [])
        finally:
            self._flip_fallback('open')

    def test_original_team_id_snapshot_at_create(self):
        self.assertEqual(
            self.task_escalated.original_team_id,
            self.team_retention,
            'original_team_id snapshot from queue.team_id at create time.')
        self.assertEqual(
            self.task_escalated.team_id, self.team_billing,
            'related-stored team_id follows queue_id.team_id.')

    def test_original_team_id_immutable_after_create(self):
        from odoo.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.task_escalated.sudo().write({
                'original_team_id': self.team_sales.id})

    # =================================================================
    # connect.agent rule matrix
    # =================================================================

    def test_supervisor_sees_only_team_agents(self):
        A = self.env['connect.agent']
        seen_ids = A.with_user(self.sup_sales).search([]).ids
        self.assertIn(self.agent_sales.id, seen_ids)
        self.assertNotIn(self.agent_support.id, seen_ids)
        self.assertNotIn(self.agent_retention.id, seen_ids)

    def test_cross_skilled_agent_visible_to_both_teams(self):
        A = self.env['connect.agent']
        seen_sales = A.with_user(self.sup_sales).search([]).ids
        seen_billing = A.with_user(self.sup_billing).search([]).ids
        self.assertIn(self.agent_cross.id, seen_sales)
        self.assertIn(self.agent_cross.id, seen_billing)

    def test_admin_sees_every_agent(self):
        A = self.env['connect.agent']
        seen_ids = A.with_user(self.admin_user).search([]).ids
        for a in (self.agent_sales, self.agent_support, self.agent_retention,
                  self.agent_billing, self.agent_cross):
            self.assertIn(a.id, seen_ids)

    # =================================================================
    # connect.team rule matrix
    # =================================================================

    def test_supervisor_sees_only_own_teams(self):
        T = self.env['connect.team']
        seen_ids = T.with_user(self.sup_sales).search([]).ids
        self.assertIn(self.team_sales.id, seen_ids)
        self.assertNotIn(self.team_support.id, seen_ids)

    def test_cross_team_supervisor_sees_both_teams(self):
        T = self.env['connect.team']
        seen_ids = T.with_user(self.sup_cross).search([]).ids
        self.assertIn(self.team_sales.id, seen_ids)
        self.assertIn(self.team_billing.id, seen_ids)
        self.assertNotIn(self.team_support.id, seen_ids)

    def test_admin_sees_every_team(self):
        T = self.env['connect.team']
        seen_ids = T.with_user(self.admin_user).search([]).ids
        for t in self.real_teams:
            self.assertIn(t.id, seen_ids)
        self.assertIn(self.team_unassigned.id, seen_ids)

    # =================================================================
    # connect.task.reservation rule matrix
    # =================================================================

    def test_supervisor_sees_only_team_reservations(self):
        Res = self.env['connect.task.reservation'].sudo()
        # timeout_at is required — the dispatcher derives it from
        # queue.reservation_timeout_seconds; here any future instant does.
        timeout_at = fields.Datetime.now() + timedelta(seconds=30)
        # Build one reservation per task.
        r_sales = Res.create({
            'task_id': self.task_sales.id,
            'agent_id': self.agent_sales.id,
            'state': 'offered',
            'timeout_at': timeout_at,
        })
        r_support = Res.create({
            'task_id': self.task_support.id,
            'agent_id': self.agent_support.id,
            'state': 'offered',
            'timeout_at': timeout_at,
        })
        ResUser = self.env['connect.task.reservation']
        seen_ids = ResUser.with_user(self.sup_sales).search([]).ids
        self.assertIn(r_sales.id, seen_ids)
        self.assertNotIn(r_support.id, seen_ids)

    # =================================================================
    # connect.supervisor.audit rule matrix
    # =================================================================

    def test_supervisor_audit_self_rows_visible(self):
        # An audit row whose supervisor_id.user_id == self is always
        # visible regardless of agent's team — covers cross-team
        # monitor/coach/barge actions an admin might allow.
        Audit = self.env['connect.supervisor.audit'].sudo()
        # The supervisor needs an agent record to sit in
        # supervisor_id; build a throwaway one bound to sup_sales.
        u = self.env['connect.user'].create({
            'username': 'tssupsalesagent',
            'domain': self.domain.id,
            'sip_enabled': False,
            'client_enabled': True,
            'user': self.sup_sales.id,
        })
        sup_agent = self.env['connect.agent'].sudo().create({
            'connect_user_id': u.id,
            'team_ids': [Command.link(self.team_sales.id)],
        })
        audit = Audit.create({
            'supervisor_id': sup_agent.id,
            # agent is on a team sup_sales DOESN'T cover.
            'agent_id': self.agent_support.id,
            'task_id': self.task_support.id,
            'action': 'monitor',
        })
        seen = self.env['connect.supervisor.audit'].with_user(
            self.sup_sales).search([('id', '=', audit.id)])
        self.assertEqual(
            len(seen), 1,
            'Self-rows must be visible regardless of agent team.')

    def test_supervisor_audit_team_rows_visible(self):
        # Even when the supervisor was not the actor, audit rows
        # whose agent.team_ids intersect connect_team_ids must be
        # visible via the team join rule.
        Audit = self.env['connect.supervisor.audit'].sudo()
        # Use admin as the supervisor_id actor; sup_sales reads via
        # the team join because agent_sales is in team_sales.
        admin_cuser = self.env['connect.user'].create({
            'user': new_test_user(self.env, login='agent_' + 'tsadminpbx').id,
            'username': 'tsadminpbx',
            'domain': self.domain.id,
            'sip_enabled': False,
            'client_enabled': True,
        })
        admin_agent = self.env['connect.agent'].sudo().create({
            'connect_user_id': admin_cuser.id,
            'team_ids': [Command.link(self.team_unassigned.id)],
        })
        audit = Audit.create({
            'supervisor_id': admin_agent.id,
            'agent_id': self.agent_sales.id,
            'task_id': self.task_sales.id,
            'action': 'coach',
        })
        seen = self.env['connect.supervisor.audit'].with_user(
            self.sup_sales).search([('id', '=', audit.id)])
        self.assertEqual(
            len(seen), 1,
            'Team-agent audit rows must be visible to that team\'s '
            'supervisor (D5).')

    def test_supervisor_audit_unrelated_rows_invisible(self):
        Audit = self.env['connect.supervisor.audit'].sudo()
        admin_cuser = self.env['connect.user'].create({
            'user': new_test_user(self.env, login='agent_' + 'tsadminpbx2').id,
            'username': 'tsadminpbx2',
            'domain': self.domain.id,
            'sip_enabled': False,
            'client_enabled': True,
        })
        admin_agent = self.env['connect.agent'].sudo().create({
            'connect_user_id': admin_cuser.id,
            'team_ids': [Command.link(self.team_unassigned.id)],
        })
        audit = Audit.create({
            'supervisor_id': admin_agent.id,
            'agent_id': self.agent_support.id,
            'task_id': self.task_support.id,
            'action': 'monitor',
        })
        seen = self.env['connect.supervisor.audit'].with_user(
            self.sup_sales).search([('id', '=', audit.id)])
        self.assertEqual(
            len(seen), 0,
            'Audit rows for other teams\' agents must be invisible.')

    # =================================================================
    # Action: clearing a supervisor demotes them out of _scoped
    # =================================================================

    def test_action_supervisor_clear_writes_with_team_membership(self):
        # When the last supervisor_ids row is removed for a user
        # they should fall out of _scoped (open mode) and into
        # _unscoped per the fallback dance.
        Team = self.env['connect.team'].sudo()
        solo = Team.create({'name': 'TS Solo Clear'})
        u = self._mk_user('ts_sup_clear')
        u.sudo().write({'group_ids': [Command.link(self.sup_group.id)]})
        solo.write({'supervisor_ids': [Command.link(u.id)]})
        u.invalidate_recordset(['group_ids'])
        self.assertIn(self.scoped_group, u.group_ids)
        # Clear supervisor — scope-group reconcile demotes.
        solo.write({'supervisor_ids': [Command.clear()]})
        u.invalidate_recordset(['group_ids', 'connect_team_ids'])
        self.assertNotIn(self.scoped_group, u.group_ids)
        self.assertIn(self.unscoped_group, u.group_ids)

    # =================================================================
    # Health invariant — supervisor_no_team
    # =================================================================

    def test_health_check_emits_supervisor_no_team_in_open_mode(self):
        # sup_empty has no team and we're in open mode: the health
        # invariant should append a warning.
        snapshot = self.env['connect.dispatcher.health'].sudo(
            )._cron_dispatch_health_check()
        warns = [w for w in snapshot['warnings']
                 if w.get('check_name') == 'supervisor_no_team']
        self.assertTrue(
            warns,
            'fallback_mode=open + an empty-team supervisor must '
            'produce one supervisor_no_team warning.')
        self.assertIn(self.sup_empty.id, warns[0].get('user_ids', []))

    def test_health_check_skips_supervisor_no_team_in_closed_mode(self):
        self._flip_fallback('closed')
        try:
            snapshot = self.env['connect.dispatcher.health'].sudo(
                )._cron_dispatch_health_check()
            warns = [w for w in snapshot['warnings']
                     if w.get('check_name') == 'supervisor_no_team']
            self.assertFalse(
                warns,
                'fallback_mode=closed: empty-team supervisors are '
                'correctly seeing only NULL-team rows by design.')
        finally:
            self._flip_fallback('open')
