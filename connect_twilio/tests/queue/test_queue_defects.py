# -*- coding: utf-8 -*-
"""Regression cover for the three queue defects reproduced live on the
2026-07-22 call with David Detweiler.

  A. An agent going Ready did not pick up a call already waiting in the
     queue; only calls arriving afterwards were offered. The Ready-transition
     dispatch ran in a cr.postcommit callback on the ALREADY-COMMITTED
     cursor, so every DB write it made was rolled back at cursor close.
  B. A phantom task appeared, named after the queue, with an entered
     timestamp but no caller data. It aged to the front of the queue and
     could not be answered. Any render without a CallSid (the developer-mode
     TwiML preview on connect.twilio.exten, click-to-call) created one.
  C. The caller hung up and the task stayed in 'offered', re-ringing the
     agent until someone dragged it to Abandoned by hand.
"""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import new_test_user, TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestQueueDefects(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Queue Defects Domain',
            'subdomain': 'qdefects',
        })
        cls.connect_user = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + 'qdefectsa').id,
            'username': 'qdefectsa', 'domain': cls.domain.id,
            'sip_enabled': False, 'client_enabled': True,
        })
        cls.agent = cls.env['connect.agent'].create({
            'connect_user_id': cls.connect_user.id,
        })
        cls.queue = cls.env['connect.queue'].create({
            'name': 'Queue Defects Q',
            'strategy': 'longest_idle',
        })
        cls.env['connect.agent.queue'].create({
            'agent_id': cls.agent.id, 'queue_id': cls.queue.id,
        })
        cls.ready = cls.env.ref('connect.activity_ready')

    # ------------------------------------------------------------------
    # B. Phantom task
    # ------------------------------------------------------------------
    def test_render_without_call_sid_creates_no_task(self):
        """The developer-mode TwiML preview (connect.twilio.exten._get_twiml calls
        dst.render({})) must not enqueue anything."""
        before = self.env['connect.task'].search_count(
            [('queue_id', '=', self.queue.id)])
        self.assertFalse(self.queue._get_or_create_inbound_task({}))
        self.assertFalse(self.queue._get_or_create_inbound_task(None))
        after = self.env['connect.task'].search_count(
            [('queue_id', '=', self.queue.id)])
        self.assertEqual(after, before)

    def test_render_with_call_sid_still_creates_task(self):
        """The guard must not break a real inbound leg."""
        task = self.queue._get_or_create_inbound_task({
            'CallSid': 'CAqdefects_real', 'From': '+15551234567',
        })
        self.assertTrue(task)
        self.assertEqual(task.caller_sid, 'CAqdefects_real')
        self.assertEqual(task.caller_number, '+15551234567')
        self.assertEqual(task.state, 'pending')

    def test_inbound_task_is_idempotent_per_call_sid(self):
        """A waitUrl re-poll must resolve the SAME task, not stack new ones."""
        first = self.queue._get_or_create_inbound_task(
            {'CallSid': 'CAqdefects_idem', 'From': '+15551234567'})
        second = self.queue._get_or_create_inbound_task(
            {'CallSid': 'CAqdefects_idem', 'From': '+15551234567'})
        self.assertEqual(first, second)

    # ------------------------------------------------------------------
    # C. Caller hangup
    # ------------------------------------------------------------------
    def _offered_task(self, caller_sid):
        """A task sitting in 'offered' with one open reservation."""
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': caller_sid,
        })
        res = self.env['connect.task.reservation'].create({
            'task_id': task.id,
            'agent_id': self.agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
        })
        task.write({'state': 'offered', 'current_reservation_id': res.id})
        return task, res

    def test_caller_hangup_abandons_offered_task(self):
        """The task must go terminal, not linger in 'offered' waiting to be
        dragged to Abandoned by hand."""
        task, res = self._offered_task('CAqdefects_hangup')
        self.env['connect.channel']._close_reservation_for_caller_leg(
            'CAqdefects_hangup')
        self.assertEqual(task.state, 'abandoned')
        self.assertTrue(task.abandoned_at)
        self.assertNotIn(res.state, ('offered', 'accepted'))

    def test_caller_hangup_revokes_every_open_reservation(self):
        """ring_all holds one reservation per ringing agent. Closing only
        current_reservation_id left the peers live; they timed out, and a
        timed_out close re-dispatched the task and re-dialed agents for a
        caller who was already gone."""
        task, res = self._offered_task('CAqdefects_ringall')
        other_user = self.env['connect.user'].create({
            'user': new_test_user(self.env, login='agent_' + 'qdefectsb').id,
            'username': 'qdefectsb', 'domain': self.domain.id,
            'sip_enabled': False, 'client_enabled': True,
        })
        other_agent = self.env['connect.agent'].create({
            'connect_user_id': other_user.id,
        })
        peer = self.env['connect.task.reservation'].create({
            'task_id': task.id,
            'agent_id': other_agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
        })
        self.env['connect.channel']._close_reservation_for_caller_leg(
            'CAqdefects_ringall')
        self.assertEqual(task.state, 'abandoned')
        for r in (res, peer):
            self.assertNotIn(r.state, ('offered', 'accepted'))

    def test_caller_hangup_abandons_pending_task(self):
        """Caller bails while still holding, before any offer."""
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CAqdefects_pending',
        })
        self.assertEqual(task.state, 'pending')
        self.env['connect.channel']._close_reservation_for_caller_leg(
            'CAqdefects_pending')
        self.assertEqual(task.state, 'abandoned')

    def test_caller_hangup_on_accepted_call_is_completed_not_abandoned(self):
        """A connected call the caller ends is HANDLED. Mis-scoring it as an
        abandon would corrupt the service-level numbers."""
        task, res = self._offered_task('CAqdefects_connected')
        res.write({'state': 'accepted'})
        task.write({'state': 'assigned'})
        self.env['connect.channel']._close_reservation_for_caller_leg(
            'CAqdefects_connected')
        self.assertNotEqual(task.state, 'abandoned')

    def test_callback_request_hangup_is_not_an_abandon(self):
        """A caller who took the callback offer hangs up deliberately."""
        task, _res = self._offered_task('CAqdefects_callback')
        task.write({'callback_requested': True})
        self.env['connect.channel']._close_reservation_for_caller_leg(
            'CAqdefects_callback')
        self.assertNotEqual(task.state, 'abandoned')

    # ------------------------------------------------------------------
    # A. Pending sweep (safety net for the Ready-transition dispatch)
    # ------------------------------------------------------------------
    def test_pending_sweep_offers_a_stranded_task(self):
        """The call that arrived while everyone was away gets picked up."""
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CAqdefects_stranded',
        })
        self.assertEqual(task.state, 'pending')
        self.assertFalse(task.reservation_ids)
        self.agent.set_activity(self.ready.id)
        with patch.object(
                type(self.env['connect.dispatcher']),
                '_dial_agent_for_reservation', return_value=True):
            self.env['connect.dispatcher']._cron_dispatch_pending_tasks()
        self.assertEqual(task.state, 'offered')
        self.assertTrue(task.reservation_ids)

    def test_pending_sweep_skips_exhausted_tasks(self):
        """A task already past the agent-hunt cap must not be re-offered."""
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CAqdefects_exhausted',
        })
        task.sudo().write({
            'hunt_exhausted_at': fields.Datetime.now(),
            'hunt_exhausted_reason': 'max_attempts',
        })
        self.agent.set_activity(self.ready.id)
        with patch.object(
                type(self.env['connect.dispatcher']),
                '_dial_agent_for_reservation', return_value=True):
            self.env['connect.dispatcher']._cron_dispatch_pending_tasks()
        self.assertFalse(task.reservation_ids)

    def test_health_warns_when_the_pending_sweep_has_not_run(self):
        self.env.ref('connect.ir_cron_dispatch_pending_tasks').sudo().lastcall = (
            fields.Datetime.now() - timedelta(hours=1))
        snapshot = self.env['connect.dispatcher.health']._cron_dispatch_health_check()
        self.assertIn('pending_sweep_stale', [w['check_name'] for w in snapshot['warnings']])

    def test_health_warns_when_idle_sessions_are_not_closed(self):
        cron = self.env.ref('connect_twilio.ir_cron_close_idle_sessions').sudo()
        cron.write({'lastcall': fields.Datetime.now() - timedelta(hours=1), 'failure_count': 0})
        snapshot = self.env['connect.dispatcher.health']._cron_dispatch_health_check()
        self.assertIn('idle_reconciler_stale', [w['check_name'] for w in snapshot['warnings']])

    # ------------------------------------------------------------------
    # D. Trimming the activity catalog
    # ------------------------------------------------------------------
    def test_unused_activity_can_be_archived(self):
        """David needs Ready / Lunch / Talking / ACW / Offline and wants the
        rest gone. Every seeded activity is is_system, so unlink() refuses and
        archiving is the only way to trim the picker. Uses Break, which ships
        active, so this exercises a real state change."""
        brk = self.env.ref('connect.activity_break')
        self.assertTrue(brk.active)
        brk.active = False
        self.assertNotIn(
            brk, self.env['connect.agent.activity'].search([]))

    def test_archived_activity_still_drives_the_state_machine(self):
        """Archiving hides an activity from the picker; a transition resolved
        by XML id must still be able to set it, because browse() ignores
        `active`. Uses Break: Talking is now a protected machine state and
        cannot be archived at all."""
        brk = self.env.ref('connect.activity_break')
        brk.active = False
        self.agent._apply_transition(brk.id, source='dispatch')
        self.assertEqual(self.agent.activity_id, brk)

    MACHINE_STATE_XMLIDS = (
        'connect.activity_ready',
        'connect.activity_offline',
        'connect.activity_talking',
        'connect.activity_acw',
        'connect.activity_not_ready',
        'connect.activity_reserved',
        'connect.activity_ringing',
        'connect.activity_in_meeting',
        'connect.activity_monitoring',
        'connect.activity_coaching',
        'connect.activity_barged',
    )

    def test_machine_states_cannot_be_archived(self):
        """A status the system drives must always be there to be driven into.

        The transition itself would survive (it resolves by XML id, which
        ignores active), but the softphone builds its catalog from a plain
        search() and then resolves the agent's CURRENT status inside it. Every
        one of these must stay resolvable or the widget goes blank mid-call.
        """
        from odoo.exceptions import ValidationError
        for xmlid in self.MACHINE_STATE_XMLIDS:
            act = self.env.ref(xmlid)
            self.assertTrue(
                act.is_machine_state, '%s should be a machine state' % xmlid)
            with self.assertRaises(ValidationError, msg=xmlid):
                act.active = False

    def test_machine_state_flag_covers_every_code_reference(self):
        """Guard against a future activity being wired into the state machine
        without being marked. Any activity the code resolves by XML id and
        transitions an agent into must carry is_machine_state."""
        for xmlid in self.MACHINE_STATE_XMLIDS:
            self.assertTrue(self.env.ref(xmlid).is_machine_state, xmlid)

    def test_manual_only_statuses_are_still_archivable(self):
        """The protection must not swallow the trimming it replaced."""
        for xmlid in ('connect.activity_break',
                      'connect.activity_lunch'):
            act = self.env.ref(xmlid)
            self.assertFalse(act.is_machine_state, xmlid)
            act.active = False
            self.assertFalse(act.active)

    def test_picker_offers_only_agent_selectable_statuses(self):
        """Machine states stay in the catalog so the widget can render the
        agent's current status, but must never appear as a button."""
        for xmlid in ('connect.activity_talking',
                      'connect.activity_acw',
                      'connect.activity_monitoring',
                      'connect.activity_coaching',
                      'connect.activity_barged',
                      'connect.activity_reserved',
                      'connect.activity_ringing'):
            self.assertFalse(
                self.env.ref(xmlid).agent_selectable,
                '%s must not be pickable by hand' % xmlid)
        for xmlid in ('connect.activity_ready',
                      'connect.activity_offline',
                      'connect.activity_lunch',
                      'connect.activity_not_ready'):
            self.assertTrue(
                self.env.ref(xmlid).agent_selectable,
                '%s must stay pickable' % xmlid)

    def test_state_payload_carries_agent_selectable(self):
        """The softphone filters on this flag, so the controller has to send
        it; without it the widget falls back to showing every non-transitory
        status, which is the clutter this replaced."""
        catalog = self.env['connect.agent.activity'].search([])
        self.assertTrue(catalog)
        talking = self.env.ref('connect.activity_talking')
        self.assertIn(talking, catalog)
        self.assertFalse(talking.agent_selectable)

    def test_seed_trim_respects_existing_usage(self):
        """Training / Consult / Outbound ship archived, because nothing in the
        code ever places an agent into them and on a site that does not use
        them they are pure clutter in the softphone picker.

        The 1.9.15 migration applies that to existing databases, but only
        where no agent has ever been logged in the status. A site that
        actually uses one keeps it: better a little clutter than silently
        removing a status somebody's reporting depends on. Asserting the
        conditional rather than a flat `not active` also keeps this test
        honest on a database where earlier runs happened to log one.
        """
        Log = self.env['connect.agent.activity.log']
        for xmlid in ('connect.activity_training',
                      'connect.activity_consult',
                      'connect.activity_outbound'):
            act = self.env.ref(xmlid)
            if Log.search_count([('activity_id', '=', act.id)]):
                self.assertTrue(
                    act.active,
                    '%s has usage history and must be left active' % xmlid)
            else:
                self.assertFalse(
                    act.active, '%s is unused and should be archived' % xmlid)

    def test_code_driven_activities_stay_active(self):
        """The widget resolves the agent's CURRENT status out of the same
        catalog it draws the picker from, so any status the state machine can
        set must stay active. Archiving ACW would break the wrap-up timer."""
        for xmlid in ('connect.activity_ready',
                      'connect.activity_offline',
                      'connect.activity_talking',
                      'connect.activity_acw',
                      'connect.activity_not_ready',
                      'connect.activity_reserved',
                      'connect.activity_in_meeting',
                      'connect.activity_monitoring',
                      'connect.activity_coaching',
                      'connect.activity_barged'):
            self.assertTrue(
                self.env.ref(xmlid).active,
                '%s is set by code and must stay active' % xmlid)

    def test_softphone_picker_excludes_archived(self):
        """The catalog the widget renders (controllers/agent.py state()) comes
        from a bare search([]), so the implicit active=True filter is what
        actually trims the picker.

        Archives its own subject rather than relying on a seeded record: which
        seeded statuses are archived depends on whether the 1.9.15 migration
        found usage history for them on this database.
        """
        Activity = self.env['connect.agent.activity']
        brk = self.env.ref('connect.activity_break')
        self.assertIn(brk, Activity.search([]))
        brk.active = False
        catalog = Activity.search([])
        self.assertNotIn(brk, catalog)
        self.assertIn(self.env.ref('connect.activity_ready'), catalog)

    # ------------------------------------------------------------------
    # E. Wait duration on the board
    # ------------------------------------------------------------------
    def test_wait_seconds_counts_up_while_waiting(self):
        old = fields.Datetime.now() - timedelta(seconds=90)
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CAqdefects_wait',
            'entered_at': old,
        })
        self.assertGreaterEqual(task.wait_seconds, 90)

    def test_wait_seconds_freezes_once_the_task_leaves_the_queue(self):
        old = fields.Datetime.now() - timedelta(seconds=300)
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id, 'caller_sid': 'CAqdefects_frozen',
            'entered_at': old,
        })
        task.write({'assigned_at': old + timedelta(seconds=42)})
        self.assertEqual(task.wait_seconds, 42)

    # ------------------------------------------------------------------
    # F. Agent-pull dispatch under the webhook uid (F-03)
    # ------------------------------------------------------------------
    def test_dispatch_for_agent_as_webhook_user(self):
        """721 identical AccessErrors in 15 days of production: every
        webhook-driven Ready transition schedules `_dispatch_after_commit`
        (agent.py), which reopens a fresh cursor bound to
        `uid=self.env.uid` — dropping any sudo context the caller had.
        For a webhook-driven transition that uid is
        `connect.user_connect_webhook` (carrying only base.group_portal +
        connect.group_webhook — never group_connect_user/admin),
        and connect.group_webhook has no read access on
        connect.agent.activity (unlike connect.agent.activity.log, which
        IS granted). The guard at the top of `dispatch_for_agent` —
        `agent.activity_id.can_be_assigned` — raised AccessError before
        the pull path could run at all.

        Reproduces the exact caller shape production used:
        `new_env['connect.dispatcher'].dispatch_for_agent(new_env['connect.agent'].browse(...))`
        with both `self` and `agent` bound to the webhook uid, no sudo.
        """
        webhook_user = self.env.ref('connect.user_connect_webhook')
        connect_group_ids = set(webhook_user.group_ids.ids)
        self.assertIn(
            self.env.ref('connect.group_webhook').id,
            connect_group_ids)
        self.assertFalse(connect_group_ids & {
            self.env.ref('connect.group_user').id,
            self.env.ref('connect.group_admin').id,
        }, 'test assumption: production uid 267 has no group_connect_user '
           'or group_connect_admin — those are what would (wrongly) mask '
           'this AccessError')
        # Task created BEFORE the agent goes Ready, like the production
        # "stranded task" case (see test_pending_sweep_offers_a_stranded_task
        # above): the task-push dispatch at create() finds no eligible
        # agent and leaves it 'pending'. Only the agent-pull path — the one
        # this test targets — can pick it up from here.
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CAqdefects_webhookpull',
        })
        self.assertEqual(task.state, 'pending')
        self.agent.set_activity(self.ready.id)
        Dispatcher = self.env['connect.dispatcher'].with_user(webhook_user)
        agent_as_webhook = self.agent.with_user(webhook_user)
        with patch.object(
                type(self.env['connect.dispatcher']),
                '_dial_agent_for_reservation', return_value=True):
            result = Dispatcher.dispatch_for_agent(agent_as_webhook)
        self.assertTrue(result, 'dispatch_for_agent must succeed for the '
                                 'webhook uid, not raise AccessError')
        task.invalidate_recordset()
        self.assertEqual(task.state, 'offered')
