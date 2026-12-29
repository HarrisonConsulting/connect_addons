# -*- coding: utf-8 -*-
"""A-02 / A-09 — the hunt stops for callers no counter can save.

A-02 (zero-candidate stop): every pre-existing hunt stop is gated on a
counter that only advances AFTER an offer is made (dial_attempts,
unreachable_attempts), on max_wait_time (~7 days on production queue 6), or
on the caller having already hung up. A caller who arrives while the only
candidate is already in unreachable-cooldown never gets an offer, so no
counter moves and none of those stops can fire: dead air, no dials, no
overflow, nothing in the logs. The `candidates_empty_since` clock plus
`queue.zero_candidate_overflow_seconds` is the stop for that caller.

A-09 (bounded hold resolution): the attempt-based `endpoints_unreachable`
stop is paced by cooldown + sweep and resolves in 2-4 minutes with the
defaults; task 814's caller abandoned at 2m31s, so the overflow treatment
was often delivered to nobody. `task.unreachable_since` plus
`queue.max_unreachable_hold_seconds` time-bounds the same stop.
"""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import new_test_user, TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestZeroCandidateStop(TransactionCase):
    """The never-offered caller reaches overflow, not dead air."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Drought Domain', 'subdomain': 'drought',
        })
        cls.queue = cls.env['connect.queue'].create({
            'name': 'Drought Q',
            'strategy': 'ring_all',
            'reservation_timeout_seconds': 30,
            'unreachable_grace_seconds': 5,
            'unreachable_cooldown_seconds': 60,
            'max_unreachable_attempts': 3,
            'redispatch_backoff_seconds': 2,
            'zero_candidate_overflow_seconds': 120,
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
        """A closed 'unreachable' reservation on a throwaway task, so the
        cooldown lookup finds it without touching the task under test."""
        now = fields.Datetime.now()
        task = self.Task.create({
            'queue_id': self.queue.id,
            'caller_sid': f'CAzc_hist_{agent.id}_{seconds_ago}',
            'state': 'abandoned',
        })
        return self.Res.create({
            'task_id': task.id, 'agent_id': agent.id,
            'state': 'closed', 'outcome': 'unreachable',
            'offered_at': now - timedelta(seconds=seconds_ago + 1),
            'timeout_at': now - timedelta(seconds=seconds_ago - 29),
            'closed_at': now - timedelta(seconds=seconds_ago),
        })

    def _pending_task(self, caller_sid, queue=None):
        """A pending task with nothing dialing yet — post-create dispatch
        stubbed out, every test drives dispatch_task explicitly."""
        with patch.object(type(self.Dispatcher), 'dispatch_task',
                          return_value=False):
            return self.Task.create({
                'queue_id': (queue or self.queue).id,
                'caller_sid': caller_sid,
                'state': 'pending',
            })

    def _backdate_drought(self, task, seconds):
        task.sudo().write({'candidates_empty_since': (
            fields.Datetime.now() - timedelta(seconds=seconds))})

    # ------------------------------------------------------------------
    # The clock
    # ------------------------------------------------------------------
    def test_empty_set_stamps_the_clock_once(self):
        """No agent on the queue at all: first dispatch stamps, second
        dispatch leaves the stamp where it was."""
        task = self._pending_task('CAzc_a')
        self.assertFalse(self.Dispatcher.dispatch_task(task))
        task.invalidate_recordset(['candidates_empty_since'])
        first = task.candidates_empty_since
        self.assertTrue(first)
        self.assertFalse(self.Dispatcher.dispatch_task(task))
        task.invalidate_recordset(['candidates_empty_since'])
        self.assertEqual(task.candidates_empty_since, first,
                         'the clock marks the START of the drought')

    def test_cooling_sole_candidate_stamps_the_clock(self):
        """The A-02 arrival: the only candidate is already in cooldown when
        the caller shows up. No offer, no counter — but the clock runs."""
        agent = self._ready_agent('zcagenta')
        self._closed_unreachable(agent, seconds_ago=1)
        task = self._pending_task('CAzc_b')
        self.assertFalse(self.Dispatcher.dispatch_task(task))
        task.invalidate_recordset(['candidates_empty_since'])
        self.assertTrue(task.candidates_empty_since)
        self.assertEqual(task.dial_attempts, 0)
        self.assertEqual(task.unreachable_attempts, 0)

    def test_busy_agents_do_not_count_as_dead_air(self):
        """Emptiness caused by the capacity filter is a normal wait: it
        must not stamp the clock, and it must CLEAR a stale one."""
        agent = self._ready_agent('zcagentb')
        # Fill the agent's voice capacity (auto-seeded max_concurrent=1)
        # with an accepted reservation on another task.
        other = self._pending_task('CAzc_c_other')
        now = fields.Datetime.now()
        self.Res.create({
            'task_id': other.id, 'agent_id': agent.id,
            'state': 'accepted', 'offered_at': now,
            'timeout_at': now + timedelta(seconds=30),
        })
        task = self._pending_task('CAzc_c')
        self._backdate_drought(task, 600)  # stale clock from earlier
        with patch.object(type(self.queue), '_push_twiml_to_call',
                          return_value=None) as push:
            self.assertFalse(self.Dispatcher.dispatch_task(task))
        task.invalidate_recordset(
            ['candidates_empty_since', 'hunt_exhausted_at', 'state'])
        self.assertFalse(task.candidates_empty_since,
                         'busy-capacity emptiness clears the clock')
        self.assertFalse(task.hunt_exhausted_at)
        self.assertEqual(task.state, 'pending')
        push.assert_not_called()

    def test_finding_candidates_clears_the_clock(self):
        agent = self._ready_agent('zcagentc')
        task = self._pending_task('CAzc_d')
        self._backdate_drought(task, 30)  # under threshold, still ticking
        with patch.object(
                type(self.Dispatcher),
                '_dial_agent_for_reservation', return_value=True):
            self.assertTrue(self.Dispatcher.dispatch_task(task))
        task.invalidate_recordset(['candidates_empty_since'])
        self.assertFalse(task.candidates_empty_since)

    # ------------------------------------------------------------------
    # The stop
    # ------------------------------------------------------------------
    def test_never_offered_task_reaches_overflow(self):
        """THE A-02 case, end to end: sole candidate in cooldown when the
        caller arrives, drought outlasts the threshold, and the next sweep
        dispatch delivers the queue's overflow treatment — with zero
        offers ever made."""
        agent = self._ready_agent('zcagentd')
        # Deep in cooldown for the whole test: closed 1s ago, 60s window.
        self._closed_unreachable(agent, seconds_ago=1)
        task = self._pending_task('CAzc_e')
        self.assertFalse(self.Dispatcher.dispatch_task(task))  # stamps
        self._backdate_drought(task, 121)
        with patch.object(type(self.Task), '_carrier_provider',
                          return_value='twilio'), \
                patch.object(type(self.queue), '_push_twiml_to_call',
                             return_value=True) as push:
            self.assertFalse(self.Dispatcher.dispatch_task(task))
        task.invalidate_recordset(
            ['state', 'hunt_exhausted_at', 'hunt_exhausted_reason',
             'dial_attempts'])
        self.assertTrue(task.hunt_exhausted_at)
        self.assertEqual(task.hunt_exhausted_reason, 'no_candidates')
        self.assertNotEqual(task.state, 'pending')
        self.assertEqual(task.dial_attempts, 0, 'never offered')
        self.assertFalse(task.reservation_ids)
        push.assert_called_once()

    def test_stop_does_not_fire_inside_the_threshold(self):
        """A set that has been empty for seconds is backoff, not death."""
        task = self._pending_task('CAzc_f')
        self.assertFalse(self.Dispatcher.dispatch_task(task))  # stamps
        self.assertFalse(self.Dispatcher.dispatch_task(task))
        task.invalidate_recordset(['state', 'hunt_exhausted_at'])
        self.assertFalse(task.hunt_exhausted_at)
        self.assertEqual(task.state, 'pending')

    def test_zero_threshold_disables_the_stop(self):
        self.queue.zero_candidate_overflow_seconds = 0
        task = self._pending_task('CAzc_g')
        self._backdate_drought(task, 100_000)
        self.assertFalse(self.Dispatcher.dispatch_task(task))
        task.invalidate_recordset(['state', 'hunt_exhausted_at'])
        self.assertFalse(task.hunt_exhausted_at)
        self.assertEqual(task.state, 'pending')

    def test_non_voice_tasks_are_exempt(self):
        """Chat/SMS/email legitimately sit pending far longer than any
        threshold — same exemption as the other hunt stops."""
        chat_queue = self.env['connect.queue'].create({
            'name': 'Drought Chat Q', 'strategy': 'longest_idle',
            'task_channel': 'chat',
            'zero_candidate_overflow_seconds': 120,
        })
        task = self._pending_task('CAzc_h', queue=chat_queue)
        self._backdate_drought(task, 100_000)
        self.assertFalse(task._candidate_drought_reason())

    def test_offer_path_never_sees_the_stop(self):
        """_hunt_exhausted_reason guards _offer_reservation; a stale clock
        there must NOT kill the task a recovered agent is about to take."""
        task = self._pending_task('CAzc_i')
        self._backdate_drought(task, 100_000)
        self.assertFalse(task._hunt_exhausted_reason())


@tagged('post_install', '-at_install')
class TestUnreachableHoldCap(TransactionCase):
    """The sole-candidate hold resolves on a configurable clock."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Hold Domain', 'subdomain': 'holdcap',
        })
        cls.queue = cls.env['connect.queue'].create({
            'name': 'Hold Q',
            'strategy': 'ring_all',
            'reservation_timeout_seconds': 30,
            'unreachable_grace_seconds': 5,
            'unreachable_cooldown_seconds': 60,
            'max_unreachable_attempts': 3,
            'max_unreachable_hold_seconds': 90,
            'max_wait_time': 300,
            'max_dial_attempts': 50,
        })
        cls.Task = cls.env['connect.task'].sudo()
        cls.Res = cls.env['connect.task.reservation'].sudo()
        cls.Dispatcher = cls.env['connect.dispatcher']

    def _pending_task(self, caller_sid):
        with patch.object(type(self.Dispatcher), 'dispatch_task',
                          return_value=False):
            return self.Task.create({
                'queue_id': self.queue.id, 'caller_sid': caller_sid,
                'state': 'pending',
            })

    def _agent(self, username):
        user = self.env['connect.user'].with_context(
            no_twilio_create=True).create({
                'user': new_test_user(self.env, login='agent_' + username).id,
                'username': username, 'domain': self.domain.id,
                'sip_enabled': False, 'client_enabled': True,
            })
        return self.env['connect.agent'].create(
            {'connect_user_id': user.id})

    def _close_offer(self, task, agent, outcome):
        now = fields.Datetime.now()
        res = self.Res.create({
            'task_id': task.id, 'agent_id': agent.id,
            'state': 'offered', 'offered_at': now,
            'timeout_at': now + timedelta(seconds=30),
        })
        with patch.object(
                type(self.Dispatcher),
                '_dial_agent_for_reservation', return_value=True):
            res._close(outcome)
        return res

    # ------------------------------------------------------------------
    # unreachable_since bookkeeping
    # ------------------------------------------------------------------
    def test_run_start_is_stamped_once_and_reset_clears_it(self):
        agent = self._agent('hcagenta')
        task = self._pending_task('CAhc_a')
        self._close_offer(task, agent, 'unreachable')
        task.invalidate_recordset(
            ['unreachable_attempts', 'unreachable_since'])
        first = task.unreachable_since
        self.assertTrue(first)
        self.assertEqual(task.unreachable_attempts, 1)

        # Second unreachable: the counter moves, the run start does not.
        self._close_offer(task, agent, 'unreachable')
        task.invalidate_recordset(
            ['unreachable_attempts', 'unreachable_since'])
        self.assertEqual(task.unreachable_attempts, 2)
        self.assertEqual(task.unreachable_since, first,
                         'the clock marks the START of the run')

        # A genuine ring-out resets counter AND clock together.
        self._close_offer(task, agent, 'timed_out')
        task.invalidate_recordset(
            ['unreachable_attempts', 'unreachable_since'])
        self.assertEqual(task.unreachable_attempts, 0)
        self.assertFalse(task.unreachable_since)

    # ------------------------------------------------------------------
    # The time cap
    # ------------------------------------------------------------------
    def test_expired_hold_stops_the_hunt_below_the_attempt_cap(self):
        """attempts=1 of 3, but the run is 91s old with a 90s cap: the
        time cap fires so overflow arrives before the caller abandons,
        instead of 2-4 attempt-paced minutes in."""
        task = self._pending_task('CAhc_b')
        task.sudo().write({
            'unreachable_attempts': 1,
            'unreachable_since': (
                fields.Datetime.now() - timedelta(seconds=91)),
        })
        self.assertEqual(
            task._hunt_exhausted_reason(), 'endpoints_unreachable')

    def test_running_hold_does_not_stop_the_hunt(self):
        task = self._pending_task('CAhc_c')
        task.sudo().write({
            'unreachable_attempts': 1,
            'unreachable_since': (
                fields.Datetime.now() - timedelta(seconds=30)),
        })
        self.assertFalse(task._hunt_exhausted_reason())

    def test_zero_hold_cap_disables_the_time_stop(self):
        self.queue.max_unreachable_hold_seconds = 0
        task = self._pending_task('CAhc_d')
        task.sudo().write({
            'unreachable_attempts': 1,
            'unreachable_since': (
                fields.Datetime.now() - timedelta(seconds=3600)),
        })
        self.assertFalse(task._hunt_exhausted_reason())

    def test_expired_hold_runs_overflow_via_dispatch(self):
        task = self._pending_task('CAhc_e')
        task.sudo().write({
            'unreachable_attempts': 1,
            'unreachable_since': (
                fields.Datetime.now() - timedelta(seconds=91)),
        })
        with patch.object(type(self.Task), '_carrier_provider',
                          return_value='twilio'), \
                patch.object(type(self.queue), '_push_twiml_to_call',
                             return_value=True) as push:
            self.assertFalse(self.Dispatcher.dispatch_task(task))
        task.invalidate_recordset(
            ['state', 'hunt_exhausted_at', 'hunt_exhausted_reason'])
        self.assertTrue(task.hunt_exhausted_at)
        self.assertEqual(
            task.hunt_exhausted_reason, 'endpoints_unreachable')
        self.assertNotEqual(task.state, 'pending')
        push.assert_called_once()
