# -*- coding: utf-8 -*-
"""F-05 / F-02 — the `unreachable` outcome and the redial-storm brakes.

Production evidence these cover (2026-07-30 log + DB forensics):

  * Of 7,226 `timed_out` reservations over 14 days, 5,547 (77%) closed less
    than five seconds after being offered, mean time open 2.9s, against a 30s
    configured `reservation_timeout_seconds`. Those are agent legs that never
    connected, recorded identically to an agent who let it ring out.
  * Task 814 produced 50 reservations against ONE agent in 2m31s and then hit
    the hunt cap. Every dispatch logged `candidate_count=1`: the dispatcher
    handed the task straight back to the sole, unreachable candidate roughly
    once a second. Every reservation carried a distinct `agent_call_sid`, so
    each was a real billable Twilio dial. Task 765 did the same thing 5,608
    times over 4h14m.

Three mechanisms are covered here:

  A. classification — `channel._agent_leg_failure_outcome`
  B. per-agent cooldown after an unreachable close
  C. redispatch backoff against an unchanged candidate set

plus the anti-stranding stop (`endpoints_unreachable`) that keeps B from
holding a caller silently when the cooled-down agent is the only candidate.
"""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import new_test_user, TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestUnreachableOutcome(TransactionCase):
    """A. Classification: `unreachable` vs `timed_out`."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Unreachable Domain', 'subdomain': 'unreach',
        })
        cls.queue = cls.env['connect.queue'].create({
            'name': 'Unreachable Q',
            'strategy': 'longest_idle',
            'reservation_timeout_seconds': 30,
            'unreachable_grace_seconds': 5,
        })
        cls.Task = cls.env['connect.task'].sudo()
        cls.Res = cls.env['connect.task.reservation'].sudo()
        cls.Channel = cls.env['connect.channel'].sudo()
        cls.ready = cls.env.ref('connect.activity_ready')
        cls.reserved = cls.env.ref('connect.activity_reserved')

    @classmethod
    def _agent(cls, username):
        user = cls.env['connect.user'].with_context(
            no_twilio_create=True).create({
                'user': new_test_user(cls.env, login='agent_' + username).id,
                'username': username, 'domain': cls.domain.id,
                'sip_enabled': False, 'client_enabled': True,
            })
        return cls.env['connect.agent'].create({'connect_user_id': user.id})

    def _offered(self, username, caller_sid, offered_ago=0):
        """An OFFERED reservation whose agent leg is still live."""
        agent = self._agent(username)
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': caller_sid,
        })
        offered_at = fields.Datetime.now() - timedelta(seconds=offered_ago)
        res = self.Res.create({
            'task_id': task.id, 'agent_id': agent.id,
            'state': 'offered', 'offered_at': offered_at,
            'timeout_at': offered_at + timedelta(
                seconds=self.queue.reservation_timeout_seconds),
            'agent_call_sid': f'CA_leg_{caller_sid}',
        })
        task.write({'state': 'offered', 'current_reservation_id': res.id})
        return agent, task, res

    # ------------------------------------------------------------------
    # _agent_leg_failure_outcome
    # ------------------------------------------------------------------
    def test_instant_leg_failure_is_unreachable(self):
        """The 77% case: the leg dies about a second in. The endpoint is not
        registered — it never rang, so this is not a timeout."""
        _agent, _task, res = self._offered('unra', 'CAunr_a', offered_ago=1)
        self.assertEqual(
            self.Channel._agent_leg_failure_outcome(res), 'unreachable')

    def test_leg_failure_past_the_grace_window_is_still_timed_out(self):
        """A leg that rang for 12s of a 30s offer really did ring. Only the
        rows the evidence is about move."""
        _agent, _task, res = self._offered('unrb', 'CAunr_b', offered_ago=12)
        self.assertEqual(
            self.Channel._agent_leg_failure_outcome(res), 'timed_out')

    def test_leg_failure_after_timeout_at_is_timed_out(self):
        """`timed_out` keeps its literal meaning: timeout_at elapsed."""
        _agent, _task, res = self._offered('unrc', 'CAunr_c', offered_ago=45)
        self.assertEqual(
            self.Channel._agent_leg_failure_outcome(res), 'timed_out')

    def test_zero_grace_disables_the_split(self):
        """Escape hatch: grace 0 restores the pre-1.10 single outcome."""
        self.queue.unreachable_grace_seconds = 0
        _agent, _task, res = self._offered('unrd', 'CAunr_d', offered_ago=1)
        self.assertEqual(
            self.Channel._agent_leg_failure_outcome(res), 'timed_out')

    # ------------------------------------------------------------------
    # End-to-end through the webhook teardown path
    # ------------------------------------------------------------------
    def test_close_for_agent_leg_records_unreachable(self):
        agent, task, res = self._offered('unre', 'CAunr_e', offered_ago=1)
        channel = self.Channel.create({
            'sid': res.agent_call_sid, 'is_queue_agent_dial': True,
            'queue_entry_id': task.id, 'reservation_id': res.id,
        })
        with patch.object(
                type(self.env['connect.dispatcher']),
                '_dial_agent_for_reservation', return_value=True):
            self.Channel._close_reservation_for_agent_leg(channel, 'no-answer')
        res.invalidate_recordset(['state', 'outcome'])
        self.assertEqual(res.state, 'closed')
        self.assertEqual(res.outcome, 'unreachable')

    def test_unreachable_close_returns_the_agent_to_ready(self):
        """`unreachable` MUST carry the same consequences as `timed_out`.

        If it were left out of `_close`'s non-success branch the agent would
        stay stuck in the transitory Reserved state and the task stuck
        'offered' with no open reservation — strictly worse than the redial
        storm the split exists to stop.
        """
        agent, task, res = self._offered('unrf', 'CAunr_f', offered_ago=1)
        agent._apply_transition(self.reserved.id, source='dispatch')
        self.assertEqual(agent.activity_id.category, 'transitory')
        with patch.object(
                type(self.env['connect.dispatcher']),
                '_dial_agent_for_reservation', return_value=True):
            res._close('unreachable')
        agent.invalidate_recordset(['activity_id'])
        self.assertEqual(agent.activity_id, self.ready)

    # ------------------------------------------------------------------
    # task.unreachable_attempts
    # ------------------------------------------------------------------
    def test_unreachable_attempts_counts_and_resets(self):
        agent, task, res = self._offered('unrg', 'CAunr_g', offered_ago=1)
        with patch.object(
                type(self.env['connect.dispatcher']),
                '_dial_agent_for_reservation', return_value=True):
            res._close('unreachable')
        task.invalidate_recordset(['unreachable_attempts'])
        self.assertEqual(task.unreachable_attempts, 1)

        # A genuine ring-out proves the endpoint is reachable after all.
        now = fields.Datetime.now()
        res2 = self.Res.create({
            'task_id': task.id, 'agent_id': agent.id,
            'state': 'offered', 'offered_at': now,
            'timeout_at': now + timedelta(seconds=30),
        })
        with patch.object(
                type(self.env['connect.dispatcher']),
                '_dial_agent_for_reservation', return_value=True):
            res2._close('timed_out')
        task.invalidate_recordset(['unreachable_attempts'])
        self.assertEqual(task.unreachable_attempts, 0)


@tagged('post_install', '-at_install')
class TestUnreachableCooldownAndBackoff(TransactionCase):
    """B + C: the two dispatcher brakes, and the anti-stranding stop."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Cooldown Domain', 'subdomain': 'cooldn',
        })
        cls.queue = cls.env['connect.queue'].create({
            'name': 'Cooldown Q',
            'strategy': 'ring_all',
            'reservation_timeout_seconds': 30,
            'unreachable_grace_seconds': 5,
            'unreachable_cooldown_seconds': 60,
            'max_unreachable_attempts': 3,
            'redispatch_backoff_seconds': 2,
            'max_wait_time': 300,
            'max_dial_attempts': 50,
        })
        cls.Task = cls.env['connect.task'].sudo()
        cls.Res = cls.env['connect.task.reservation'].sudo()
        cls.Dispatcher = cls.env['connect.dispatcher']
        cls.ready = cls.env.ref('connect.activity_ready')

    @classmethod
    def _ready_agent(cls, username):
        user = cls.env['connect.user'].with_context(
            no_twilio_create=True).create({
                'user': new_test_user(cls.env, login='agent_' + username).id,
                'username': username, 'domain': cls.domain.id,
                'sip_enabled': False, 'client_enabled': True,
            })
        agent = cls.env['connect.agent'].create({'connect_user_id': user.id})
        cls.env['connect.agent.queue'].create({
            'agent_id': agent.id, 'queue_id': cls.queue.id,
        })
        agent.set_activity(cls.ready.id)
        return agent

    def _closed_unreachable(self, agent, seconds_ago=0):
        """A closed 'unreachable' reservation on its own throwaway task, so
        the cooldown lookup has something to find without disturbing the
        task under test."""
        now = fields.Datetime.now()
        task = self.Task.create({
            'queue_id': self.queue.id,
            'caller_sid': f'CAcd_hist_{agent.id}_{seconds_ago}',
            'state': 'abandoned',
        })
        return self.Res.create({
            'task_id': task.id, 'agent_id': agent.id,
            'state': 'closed', 'outcome': 'unreachable',
            'offered_at': now - timedelta(seconds=seconds_ago + 1),
            'timeout_at': now - timedelta(seconds=seconds_ago - 29),
            'closed_at': now - timedelta(seconds=seconds_ago),
        })

    def _pending_task(self, caller_sid):
        """A pending task with nothing dialing yet.

        `connect.task.create` dispatches synchronously, so the post-create
        dispatch is stubbed out — every test here drives `dispatch_task`
        explicitly and needs a known starting point.
        """
        with patch.object(type(self.Dispatcher), 'dispatch_task',
                          return_value=False):
            return self.Task.create({
                'queue_id': self.queue.id, 'caller_sid': caller_sid,
                'state': 'pending',
            })

    def _recycle_to_pending(self, task):
        """Put an offered task back to 'pending' with its agents Ready.

        This is the state the real redispatch cycle lands in: `_close`
        revokes the offer AND returns the agent from the transitory Reserved
        activity to Ready. Closing the reservation row alone would leave
        every agent unassignable, so the next `dispatch_task` would find no
        candidates and the backoff assertions below would pass for entirely
        the wrong reason.
        """
        agents = task.reservation_ids.mapped('agent_id')
        task.reservation_ids.filtered(
            lambda r: r.state != 'closed').write({
                'state': 'closed', 'outcome': 'revoked',
                'closed_at': fields.Datetime.now()})
        for agent in agents:
            agent.set_activity(self.ready.id)
        task.write({'state': 'pending', 'current_reservation_id': False})

    # ------------------------------------------------------------------
    # B. Per-agent cooldown
    # ------------------------------------------------------------------
    def test_recent_unreachable_removes_the_agent_from_candidates(self):
        agent = self._ready_agent('cdagenta')
        task = self._pending_task('CAcd_a')
        self.assertIn(
            agent, self.Dispatcher._candidate_agents_for_task(task),
            'sanity: a Ready, queue-assigned agent is a candidate')
        self._closed_unreachable(agent, seconds_ago=1)
        self.assertNotIn(
            agent, self.Dispatcher._candidate_agents_for_task(task))

    def test_cooldown_expires(self):
        agent = self._ready_agent('cdagentb')
        task = self._pending_task('CAcd_b')
        self._closed_unreachable(agent, seconds_ago=120)  # > 60s cooldown
        self.assertIn(
            agent, self.Dispatcher._candidate_agents_for_task(task))

    def test_zero_cooldown_disables_the_filter(self):
        self.queue.unreachable_cooldown_seconds = 0
        agent = self._ready_agent('cdagentc')
        task = self._pending_task('CAcd_c')
        self._closed_unreachable(agent, seconds_ago=1)
        self.assertIn(
            agent, self.Dispatcher._candidate_agents_for_task(task))

    def test_cooldown_blocks_the_agent_pull_path_too(self):
        """`_close` transitions the failed agent back to Ready, whose
        postcommit fires `dispatch_for_agent`. That path never touches
        `_candidate_agents_for_task`, so the cooldown has to be enforced in
        `_agent_eligible_for_task` as well or the pull side of the loop
        survives the fix."""
        agent = self._ready_agent('cdagentd')
        task = self._pending_task('CAcd_d')
        self.assertTrue(
            self.Dispatcher._agent_eligible_for_task(agent, task))
        self._closed_unreachable(agent, seconds_ago=1)
        self.assertFalse(
            self.Dispatcher._agent_eligible_for_task(agent, task))

    def test_sole_cooled_candidate_holds_the_task_pending(self):
        """The task must NOT be offered (that is the storm) and must NOT be
        terminated (that would drop a caller who might still be served once
        the endpoint recovers). It stays pending for the sweep."""
        agent = self._ready_agent('cdagente')
        self._closed_unreachable(agent, seconds_ago=1)
        task = self._pending_task('CAcd_e')
        with patch.object(
                type(self.Dispatcher),
                '_dial_agent_for_reservation', return_value=True):
            self.assertFalse(self.Dispatcher.dispatch_task(task))
        task.invalidate_recordset(['state'])
        self.assertEqual(task.state, 'pending')
        self.assertFalse(task.reservation_ids)
        self.assertFalse(task.hunt_exhausted_at)

    # ------------------------------------------------------------------
    # Anti-stranding stop
    # ------------------------------------------------------------------
    def test_consecutive_unreachable_attempts_stop_the_hunt(self):
        """Without this, a caller on a queue whose only candidate is in
        cooldown waits out max_wait_time in silence — and production queue 6
        has a max_wait_time of ~7 days. At the cap the queue's overflow
        treatment runs instead."""
        task = self._pending_task('CAcd_f')
        task.unreachable_attempts = self.queue.max_unreachable_attempts - 1
        self.assertFalse(task._hunt_exhausted_reason())
        task.unreachable_attempts = self.queue.max_unreachable_attempts
        self.assertEqual(
            task._hunt_exhausted_reason(), 'endpoints_unreachable')

    def test_max_unreachable_attempts_zero_disables_the_stop(self):
        self.queue.max_unreachable_attempts = 0
        task = self._pending_task('CAcd_g')
        task.unreachable_attempts = 10_000
        self.assertFalse(task._hunt_exhausted_reason())

    def test_exhausted_hunt_runs_overflow_and_leaves_the_pool(self):
        task = self._pending_task('CAcd_h')
        task.unreachable_attempts = self.queue.max_unreachable_attempts
        with patch.object(type(self.Task), '_carrier_provider',
                          return_value='twilio'), \
                patch.object(type(self.queue), '_push_twiml_to_call',
                             return_value=True):
            self.assertFalse(self.Dispatcher.dispatch_task(task))
        task.invalidate_recordset(
            ['state', 'hunt_exhausted_at', 'hunt_exhausted_reason'])
        self.assertTrue(task.hunt_exhausted_at)
        self.assertEqual(task.hunt_exhausted_reason, 'endpoints_unreachable')
        self.assertNotEqual(task.state, 'pending')

    # ------------------------------------------------------------------
    # C. Redispatch backoff
    # ------------------------------------------------------------------
    def test_backoff_suppresses_an_identical_candidate_set(self):
        # A long window rather than the 2s default so the assertion is about
        # the candidate key, not about how fast the test machine is.
        self.queue.redispatch_backoff_seconds = 60
        agent = self._ready_agent('cdagenti')
        task = self._pending_task('CAcd_i')
        with patch.object(
                type(self.Dispatcher),
                '_dial_agent_for_reservation', return_value=True):
            self.assertTrue(self.Dispatcher.dispatch_task(task))
        self.assertEqual(len(task.reservation_ids), 1)
        self.assertEqual(task.last_candidate_key, str(agent.id))

        # Back to pending with the same single candidate — the exact shape
        # of task 814's loop.
        self._recycle_to_pending(task)
        with patch.object(
                type(self.Dispatcher),
                '_dial_agent_for_reservation', return_value=True):
            self.assertFalse(self.Dispatcher.dispatch_task(task))
        self.assertEqual(len(task.reservation_ids), 1,
                         'no second offer inside the backoff window')

    def test_backoff_lapses(self):
        agent = self._ready_agent('cdagentj')
        task = self._pending_task('CAcd_j')
        with patch.object(
                type(self.Dispatcher),
                '_dial_agent_for_reservation', return_value=True):
            self.assertTrue(self.Dispatcher.dispatch_task(task))
        self._recycle_to_pending(task)
        task.write({'last_dispatch_at': (
            fields.Datetime.now() - timedelta(seconds=30))})
        with patch.object(
                type(self.Dispatcher),
                '_dial_agent_for_reservation', return_value=True):
            self.assertTrue(self.Dispatcher.dispatch_task(task))
        self.assertEqual(len(task.reservation_ids), 2)

    def test_backoff_does_not_block_a_changed_candidate_set(self):
        """A newly-Ready agent is exactly the case that must NOT be delayed:
        the whole point of the pull path is that a caller waiting on an
        unstaffed queue gets served the instant somebody arrives."""
        self._ready_agent('cdagentk')
        task = self._pending_task('CAcd_k')
        with patch.object(
                type(self.Dispatcher),
                '_dial_agent_for_reservation', return_value=True):
            self.assertTrue(self.Dispatcher.dispatch_task(task))
        self._recycle_to_pending(task)
        self._ready_agent('cdagentl')  # candidate set changed
        with patch.object(
                type(self.Dispatcher),
                '_dial_agent_for_reservation', return_value=True):
            self.assertTrue(self.Dispatcher.dispatch_task(task))
        self.assertGreater(len(task.reservation_ids), 1)

    def test_zero_backoff_disables_the_brake(self):
        self.queue.redispatch_backoff_seconds = 0
        self._ready_agent('cdagentm')
        task = self._pending_task('CAcd_m')
        with patch.object(
                type(self.Dispatcher),
                '_dial_agent_for_reservation', return_value=True):
            self.assertTrue(self.Dispatcher.dispatch_task(task))
        self._recycle_to_pending(task)
        with patch.object(
                type(self.Dispatcher),
                '_dial_agent_for_reservation', return_value=True):
            self.assertTrue(self.Dispatcher.dispatch_task(task))
        self.assertEqual(len(task.reservation_ids), 2)
