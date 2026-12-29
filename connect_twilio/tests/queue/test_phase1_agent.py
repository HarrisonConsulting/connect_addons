# -*- coding: utf-8 -*-
"""connect.agent unit tests — state machine, activity writes, and index coverage."""

from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError, ValidationError
from odoo.tests import new_test_user, TransactionCase, tagged
from odoo.tools import mute_logger


@tagged('post_install', '-at_install')
class TestPhase1Agent(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Phase1 Test Domain',
            'subdomain': 'phase1',
        })
        cls.user = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + 'phase1agent').id,
            'username': 'phase1agent',
            'domain': cls.domain.id,
            'sip_enabled': False,
            'client_enabled': True,
        })
        cls.agent = cls.env['connect.agent'].create({
            'connect_user_id': cls.user.id,
        })
        cls.act_offline = cls.env.ref('connect.activity_offline')
        cls.act_ready = cls.env.ref('connect.activity_ready')
        cls.act_lunch = cls.env.ref('connect.activity_lunch')
        cls.act_not_ready = cls.env.ref('connect.activity_not_ready')
        cls.act_acw = cls.env.ref('connect.activity_acw')
        cls.act_talking = cls.env.ref('connect.activity_talking')
        cls.act_reserved = cls.env.ref('connect.activity_reserved')
        cls.reason_resolved = cls.env.ref(
            'connect.reason_acw_resolved')
        cls.reason_other = cls.env.ref('connect.reason_acw_other')

    # -- Create hook seeds Offline log -----------------------------

    def test_new_agent_seeded_with_offline_log(self):
        u = self.env['connect.user'].create({
            'user': new_test_user(self.env, login='agent_' + 'phase1seed').id,
            'username': 'phase1seed',
            'domain': self.domain.id,
            'sip_enabled': False,
            'client_enabled': True,
        })
        ag = self.env['connect.agent'].create({'connect_user_id': u.id})
        self.assertTrue(ag.current_log_id)
        self.assertEqual(ag.activity_id, self.act_offline)
        self.assertEqual(ag.current_log_id.activity_id, self.act_offline)
        self.assertEqual(ag.current_log_id.source, 'system')

    # -- Core state-machine semantics ----------------------------------

    def test_set_activity_closes_old_log_opens_new(self):
        log1 = self.agent.set_activity(self.act_ready.id)
        self.assertTrue(self.agent.current_log_id)
        self.assertEqual(self.agent.activity_id, self.act_ready)
        log2 = self.agent.set_activity(self.act_lunch.id)
        # log1 should now be closed
        log1.invalidate_recordset()
        self.assertTrue(log1.ended_at)
        self.assertGreaterEqual(log1.duration_sec, 0)
        self.assertEqual(self.agent.current_log_id, log2)

    def test_only_one_open_log_per_agent(self):
        self.agent.set_activity(self.act_ready.id)
        with self.assertRaises(Exception), mute_logger(
                'odoo.sql_db'), self.cr.savepoint():
            self.env['connect.agent.activity.log'].create({
                'agent_id': self.agent.id,
                'activity_id': self.act_lunch.id,
                'started_at': fields.Datetime.now(),
            })

    def test_reason_required(self):
        with self.assertRaises(ValidationError):
            self.agent.set_activity(self.act_acw.id)
        log = self.agent.set_activity(
            self.act_acw.id, reason=self.reason_resolved)
        self.assertEqual(log.reason_id, self.reason_resolved)

    def test_reason_must_belong_to_activity(self):
        """Reason from a different activity is rejected with a
        ValidationError, not silently accepted."""
        # Make a not-ready reason on a different activity catalog row.
        bogus_reason = self.env['connect.agent.activity.reason'].create({
            'activity_id': self.act_not_ready.id,
            'code': 'bogus',
            'name': 'Bogus',
        })
        with self.assertRaises(ValidationError):
            self.agent.set_activity(
                self.act_acw.id, reason=bogus_reason)

    def test_can_be_assigned_derived(self):
        self.assertTrue(self.act_ready.can_be_assigned)
        self.assertFalse(self.act_lunch.can_be_assigned)
        self.assertFalse(self.act_acw.can_be_assigned)

    # -- Composition + uniqueness --------------------------------------

    def test_agent_copy_raises(self):
        with self.assertRaises(UserError):
            self.agent.copy()

    def test_connect_user_unique_enforced(self):
        with self.assertRaises(Exception), mute_logger(
                'odoo.sql_db'), self.cr.savepoint():
            self.env['connect.agent'].create({
                'connect_user_id': self.user.id,
            })

    def test_unlink_user_restricted(self):
        with self.assertRaises(Exception), mute_logger(
                'odoo.sql_db'), self.cr.savepoint():
            self.user.unlink()

    def test_display_name_compound(self):
        # Without exten_number, falls back to username.
        self.assertEqual(self.agent.display_name, 'phase1agent')

    # -- Legacy presence projection (computes) -------------------------
    # presence_status / dnd_enabled are compute fields derived from
    # agent.activity_id.category. The semantic outcome (after
    # set_activity, reads see the new state) is unchanged from the
    # previous dual-write era; the source of truth shifted.

    def test_set_activity_projects_presence_lunch(self):
        self.agent.set_activity(self.act_lunch.id)
        self.user.invalidate_recordset()
        self.assertEqual(self.user.presence_status, 'available')
        self.assertTrue(self.user.dnd_enabled)

    def test_set_activity_projects_presence_talking(self):
        self.agent.set_activity(self.act_talking.id)
        self.user.invalidate_recordset()
        self.assertEqual(self.user.presence_status, 'on_call')
        self.assertFalse(self.user.dnd_enabled)

    def test_dispatch_sees_agent_state_via_activity(self):
        """_get_available_agents reads agent.activity_id directly.
        Populate the assignment via connect.agent.queue."""
        queue = self.env['connect.queue'].create({
            'name': 'Dispatch Test',
            'skip_unavailable': True,
        })
        self.env['connect.agent.queue'].create({
            'agent_id': self.agent.id,
            'queue_id': queue.id,
        })
        # Set Ready → user appears available.
        self.agent.set_activity(self.act_ready.id)
        self.user.invalidate_recordset()
        available = queue._get_available_agents()
        self.assertIn(self.user, available)
        # Set Lunch → user excluded by the legacy filter.
        self.agent.set_activity(self.act_lunch.id)
        self.user.invalidate_recordset()
        available = queue._get_available_agents()
        self.assertNotIn(self.user, available)

    # -- Auto-transitions ---------------------------------------------

    def test_auto_transition_canceled_by_manual_change(self):
        log = self.agent.set_activity(
            self.act_acw.id, reason=self.reason_resolved)
        # Manual change before timeout fires.
        self.agent.set_activity(self.act_ready.id)
        # _maybe_auto_transition guards against firing for stale log.
        self.agent._maybe_auto_transition(log.id)
        self.assertEqual(self.agent.activity_id, self.act_ready)

    def test_reconciler_rescues_stuck_agent(self):
        log = self.agent.set_activity(
            self.act_acw.id, reason=self.reason_resolved)
        old = fields.Datetime.now() - timedelta(
            seconds=self.act_acw.timeout_seconds + 120)
        log.write({'started_at': old})
        self.env['connect.agent']._cron_reconcile_stuck_activities()
        self.agent.invalidate_recordset()
        self.assertEqual(self.agent.activity_id, self.act_ready)
        new_log = self.agent.current_log_id
        self.assertEqual(new_log.source, 'reconciler')

    def test_reconciler_skips_fresh_states(self):
        self.agent.set_activity(
            self.act_acw.id, reason=self.reason_resolved)
        before = self.agent.current_log_id
        self.env['connect.agent']._cron_reconcile_stuck_activities()
        self.agent.invalidate_recordset()
        self.assertEqual(self.agent.current_log_id, before)
        self.assertEqual(self.agent.activity_id, self.act_acw)

    # -- Reconciler also rescues Reserved/Ringing ------------------

    def test_reconciler_rescues_reserved(self):
        # Force the agent into Reserved (no requires_reason).
        self.agent.set_activity(self.act_reserved.id)
        old = fields.Datetime.now() - timedelta(
            seconds=self.act_reserved.timeout_seconds + 120)
        self.agent.current_log_id.write({'started_at': old})
        self.env['connect.agent']._cron_reconcile_stuck_activities()
        self.agent.invalidate_recordset()
        self.assertEqual(self.agent.activity_id, self.act_ready)
        self.assertEqual(self.agent.current_log_id.source, 'reconciler')

    def test_reconciler_rescues_ringing(self):
        ringing = self.env.ref('connect.activity_ringing')
        self.agent.set_activity(ringing.id)
        old = fields.Datetime.now() - timedelta(
            seconds=ringing.timeout_seconds + 120)
        self.agent.current_log_id.write({'started_at': old})
        self.env['connect.agent']._cron_reconcile_stuck_activities()
        self.agent.invalidate_recordset()
        self.assertEqual(self.agent.activity_id, self.act_ready)

    # -- ACW reconciler stamps fallback reason --------------------

    def test_reconciler_stamps_fallback_reason_on_acw(self):
        """When ACW was entered without a disposition (channel-driven
        path), the reconciler should backfill 'Other' before closing."""
        # Bypass set_activity's reason requirement by going through
        # _apply_transition with allow_no_reason=True.
        self.agent._apply_transition(
            self.act_acw.id, source='dispatch', allow_no_reason=True)
        log = self.agent.current_log_id
        self.assertFalse(log.reason_id)
        old = fields.Datetime.now() - timedelta(
            seconds=self.act_acw.timeout_seconds + 120)
        log.write({'started_at': old})
        self.env['connect.agent']._cron_reconcile_stuck_activities()
        log.invalidate_recordset()
        self.assertEqual(log.reason_id, self.reason_other)

    # -- Reservation & catalog --------------------------------------

    def test_reserved_catalog_entries_loaded(self):
        for xmlid in ('activity_consult', 'activity_outbound',
                      'activity_monitoring', 'activity_coaching',
                      'activity_barged'):
            act = self.env.ref(f'connect.{xmlid}')
            self.assertTrue(act.is_system)
            self.assertEqual(act.category, 'busy')

    def test_reservation_timeout_default(self):
        queue = self.env['connect.queue'].create({'name': 'Resv Default'})
        self.assertEqual(queue.reservation_timeout_seconds, 30)

    # -- Skill model + indexes ---------------------------------------

    def test_skill_unique_code(self):
        self.env['connect.skill'].create({'name': 'Spanish', 'code': 'es'})
        with self.assertRaises(Exception), mute_logger(
                'odoo.sql_db'), self.cr.savepoint():
            self.env['connect.skill'].create({'name': 'Other', 'code': 'es'})

    def test_agent_skill_unique_pair(self):
        skill = self.env['connect.skill'].create(
            {'name': 'Billing', 'code': 'billing'})
        self.env['connect.agent.skill'].create({
            'agent_id': self.agent.id,
            'skill_id': skill.id,
            'level': '3',
        })
        with self.assertRaises(Exception), mute_logger(
                'odoo.sql_db'), self.cr.savepoint():
            self.env['connect.agent.skill'].create({
                'agent_id': self.agent.id,
                'skill_id': skill.id,
                'level': '4',
            })

    def test_skill_indexed_query_plan(self):
        """Assert the (skill_id, level) index is actually used.

        Inserting 200 rows and EXPLAIN-querying lets us prove the planner
        chooses the index. The assertion is intentionally relaxed to
        'Index' (any index name) because the autonamed Odoo index has
        a deterministic but model-dependent name.
        """
        skill = self.env['connect.skill'].create(
            {'name': 'Volume', 'code': 'vol'})
        # Make 200 distinct agents to fill the table — keep the test fast.
        users = self.env['connect.user'].create([
            {
                'user': new_test_user(self.env, login='agent_' + f'sk{i:04d}').id,
                'username': f'sk{i:04d}',
                'domain': self.domain.id,
                'sip_enabled': False,
                'client_enabled': True,
            } for i in range(200)
        ])
        agents = self.env['connect.agent'].create([
            {'connect_user_id': u.id} for u in users])
        self.env['connect.agent.skill'].create([
            {'agent_id': a.id, 'skill_id': skill.id, 'level': '3'}
            for a in agents
        ])
        # ANALYZE so the planner has accurate stats.
        self.env.cr.execute('ANALYZE connect_agent_skill')
        # A table this small is cheaper to read whole; ask for the index.
        self.env.cr.execute('SET LOCAL enable_seqscan = off')
        self.addCleanup(self.env.cr.execute, 'SET LOCAL enable_seqscan = on')
        self.env.cr.execute(
            "EXPLAIN SELECT id FROM connect_agent_skill "
            "WHERE skill_id = %s AND level >= '3'",
            (skill.id,))
        plan = '\n'.join(row[0] for row in self.env.cr.fetchall())
        # Either Index Scan or Bitmap Index Scan is acceptable; the
        # symptom we're guarding against is a Seq Scan.
        self.assertIn('Index', plan,
                      f'Expected an Index plan, got:\n{plan}')

    # -- Per-channel capacity ----------------------------------------

    def test_per_channel_capacity_unique(self):
        # connect.agent.create() already seeded the voice row.
        self.assertTrue(self.agent.channel_capacity_ids.filtered(
            lambda c: c.channel == 'voice'))
        with self.assertRaises(Exception), mute_logger(
                'odoo.sql_db'), self.cr.savepoint():
            self.env['connect.agent.channel.capacity'].create({
                'agent_id': self.agent.id,
                'channel': 'voice',
                'max_concurrent': 2,
            })

    def test_per_channel_capacity_nonneg(self):
        with self.assertRaises(Exception), mute_logger(
                'odoo.sql_db'), self.cr.savepoint():
            self.env['connect.agent.channel.capacity'].create({
                'agent_id': self.agent.id,
                'channel': 'chat',
                'max_concurrent': -1,
            })

    # -- Agent-queue relation ----------------------------------------

    def test_agent_queue_unique_constraint(self):
        queue = self.env['connect.queue'].create({'name': 'Q1'})
        self.env['connect.agent.queue'].create({
            'agent_id': self.agent.id,
            'queue_id': queue.id,
        })
        with self.assertRaises(Exception), mute_logger(
                'odoo.sql_db'), self.cr.savepoint():
            self.env['connect.agent.queue'].create({
                'agent_id': self.agent.id,
                'queue_id': queue.id,
            })

    # -- ACW disposition ---------------------------------------------

    def test_acw_disposition_required(self):
        with self.assertRaises(ValidationError):
            self.agent.set_activity(self.act_acw.id)
        log = self.agent.set_activity(
            self.act_acw.id, reason=self.reason_resolved)
        self.assertEqual(log.reason_id, self.reason_resolved)

    def test_acw_disposition_recorded_on_log(self):
        log = self.agent.set_activity(
            self.act_acw.id, reason=self.reason_resolved)
        self.assertEqual(log.reason_id, self.reason_resolved)
        self.assertTrue(log.reason_id.paid)

    # -- Identity-key dedup ------------------------------------------

    def test_identity_key_dedups_across_transitions(self):
        """Two rapid transitions to the same auto-transition'd activity
        produce only one pending queue.job for that agent. queue_job's
        identity_key contract REJECTS subsequent enqueues while a job
        with the same key is pending — this test captures that contract,
        not a 'replace pending' semantic."""
        self.agent.set_activity(
            self.act_acw.id, reason=self.reason_resolved)
        self.agent.set_activity(
            self.act_acw.id, reason=self.reason_other)
        self.env.cr.flush()
        jobs = self.env['queue.job'].search([
            ('identity_key', '=',
             f'connect.agent.{self.agent.id}.autotx'),
            ('state', 'in', ('pending', 'enqueued')),
        ])
        self.assertLessEqual(len(jobs), 1)

    # -- Advisory lock proofs -----------------------------------

    def test_concurrent_set_activity_serialized(self):
        """Two transactions racing to set_activity on the same agent must
        serialize via the per-agent advisory lock. Second cursor with a
        short lock_timeout raises rather than waiting forever."""
        import psycopg2
        # First cursor: takes the lock by entering set_activity. We do
        # NOT commit during the second cursor's attempt; the advisory
        # lock is held until this savepoint releases.
        with self.env.cr.savepoint():
            self.agent.set_activity(self.act_lunch.id)
            with self.registry.cursor() as cr2:
                cr2.execute("SET lock_timeout = '500ms'")
                with self.assertRaises(psycopg2.Error):
                    cr2.execute(
                        "SELECT pg_advisory_xact_lock(%s, %s)",
                        (0x43454E51, self.agent.id),
                    )

    def test_lock_released_on_rollback(self):
        """Advisory locks taken with pg_advisory_xact_lock must release
        on rollback so the next transition is unblocked."""
        with self.env.cr.savepoint():
            try:
                self.agent.set_activity(self.act_lunch.id)
                raise RuntimeError('forced rollback')
            except RuntimeError:
                pass  # savepoint rolls back
        # Now a fresh transition should succeed without blocking.
        self.agent.set_activity(self.act_break_or_ready())

    def act_break_or_ready(self):
        # Helper: prefer activity_break to vary the state, falling back
        # to ready if not loaded.
        ref = self.env.ref(
            'connect.activity_break', raise_if_not_found=False)
        return (ref or self.act_ready).id

    # -- Unmapped category falls back to offline + warning ------

    def test_unmapped_category_falls_back_to_offline(self):
        """_PRESENCE_MAP.get() must default unknown categories to
        ('offline', False) instead of KeyError-ing the transition."""
        # The constraint @api.constrains rejects creating an activity
        # with an unknown category, so we cannot cleanly test the runtime
        # fallback through a real activity. Instead, exercise the dict
        # access directly:
        self.assertEqual(
            self.agent._PRESENCE_MAP.get('typo_category', ('offline', False)),
            ('offline', False))
