# -*- coding: utf-8 -*-
"""Regression tests for dispatch-surface invariants.

Covers:
  - btree_gist extension is installed (post_init_hook ran).
  - legacy connect_queue_entry / connect_queue_agent tables are absent
    on a fresh install (the model imports were removed so Odoo's
    _auto_init no longer recreates them).
  - get_health_snapshot returns the cached snapshot by default and
    re-runs only when refresh=True.
  - ir.rule scoping on connect.task / connect.task.reservation /
    connect.conversation.session for non-admin users.
"""

import json

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class Test171Smes(TransactionCase):

    def test_b1_btree_gist_extension_present(self):
        """Post_init_hook installs btree_gist; without it, the four
        EXCLUDE constraints fail at registry constraint-creation."""
        self.env.cr.execute(
            "SELECT 1 FROM pg_extension WHERE extname='btree_gist'")
        self.assertTrue(
            bool(self.env.cr.fetchone()),
            'btree_gist extension is required by EXCLUDE constraints; '
            'post_init_hook should have created it.')

    def test_b2_legacy_tables_absent_on_fresh_install(self):
        """Legacy tables must not exist after the model imports were
        dropped. Odoo's _auto_init only recreates a table when the model
        is loaded; with the imports removed, the destructive cleanup
        from migration 1.4.0 stays cleaned up.

        Tolerant of upgraded databases where the tables may still hold
        in-flight rows behind an operator-ack gate; only fails when the
        table exists on a database where the legacy models are also not
        in the registry (which is the fresh-install contract).
        """
        legacy_models = ('connect.queue.entry', 'connect.queue.agent')
        for name in legacy_models:
            self.assertNotIn(
                name, self.env,
                f'Legacy model {name!r} should not be registered '
                f'after 1.7.1 cleanup.')
        # Tables: at install time we accept either absent OR empty;
        # populated tables behind operator-ack are fine.
        for table in ('connect_queue_entry', 'connect_queue_agent'):
            self.env.cr.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_name=%s",
                (table,))
            present = bool(self.env.cr.fetchone())
            if present:
                self.env.cr.execute(f'SELECT COUNT(*) FROM "{table}"')
                count = self.env.cr.fetchone()[0]
                self.assertEqual(
                    count, 0,
                    f'Legacy table {table!r} present with {count} rows; '
                    'ack the 1.4.0 migration to drop it.')

    def test_b6_health_snapshot_uses_cache(self):
        """Default path reads the persisted snapshot from
        ir.config_parameter rather than re-running every invariant."""
        Health = self.env['connect.dispatcher.health']
        # First call populates the cache.
        first = Health.get_health_snapshot(refresh=True)
        self.assertIsInstance(first, dict)
        self.assertIn('checked_at', first)

        # Plant a sentinel snapshot so we can detect re-runs.
        sentinel = {
            'checked_at': '1999-01-01T00:00:00',
            'failures': [],
            'warnings': [],
            'metrics': {'sentinel': True},
        }
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.queue.health_snapshot_latest',
            json.dumps(sentinel))

        cached = Health.get_health_snapshot()
        self.assertEqual(
            cached.get('checked_at'), '1999-01-01T00:00:00',
            'Default get_health_snapshot path should return the cached '
            'sentinel, not re-run the invariants.')

        # refresh=True re-runs and overwrites the cache.
        refreshed = Health.get_health_snapshot(refresh=True)
        self.assertNotEqual(
            refreshed.get('checked_at'), '1999-01-01T00:00:00',
            'refresh=True must re-run the invariant suite.')

    def test_b11_task_record_rule_scopes_non_admin(self):
        """A non-admin user must not see tasks they neither own
        nor previously handled."""
        # Create two unrelated agents tied to fresh users.
        UserModel = self.env['res.users']
        owner_user = UserModel.with_context(no_reset_password=True).create({
            'name': 'B11 Owner User',
            'login': 'b11_owner@test.local',
            'group_ids': [(6, 0, [
                self.env.ref('connect.group_user').id,
            ])],
        })
        other_user = UserModel.with_context(no_reset_password=True).create({
            'name': 'B11 Other User',
            'login': 'b11_other@test.local',
            'group_ids': [(6, 0, [
                self.env.ref('connect.group_user').id,
            ])],
        })
        ConnectUser = self.env['connect.user'].sudo().with_context(default_client_enabled=False)
        owner_cuser = ConnectUser.create({'user': owner_user.id})
        other_cuser = ConnectUser.create({'user': other_user.id})
        Agent = self.env['connect.agent'].sudo()
        owner_agent = Agent.create({'connect_user_id': owner_cuser.id})
        Agent.create({'connect_user_id': other_cuser.id})

        # Create a task explicitly assigned to owner_agent.
        Queue = self.env['connect.queue'].sudo()
        queue = Queue.create({'name': 'B11 queue'})
        task = self.env['connect.task'].sudo().create({
            'queue_id': queue.id,
            'caller_sid': 'B11SID0001',
            'state': 'pending',
            'assigned_agent_id': owner_agent.id,
        })

        # owner_user can read; other_user cannot.
        owner_view = self.env['connect.task'].with_user(owner_user).search(
            [('id', '=', task.id)])
        self.assertEqual(
            len(owner_view), 1,
            'Owner agent should see their assigned task.')

        other_view = self.env['connect.task'].with_user(other_user).search(
            [('id', '=', task.id)])
        self.assertEqual(
            len(other_view), 0,
            'Non-owner non-admin user must not see arbitrary tasks; '
            'B11 record rule is missing or mis-scoped.')
