# -*- coding: utf-8 -*-
"""Agent-hunt bounding — connect.task._hunt_exhausted_reason /
_stop_exhausted_hunt and the dispatcher guards that consume them.

Regression cover for the incident where one inbound call whose target
(a deregistered SIP/client endpoint) never answered was redialed ~4,700
times over four hours: the redispatch cycle (reservation timeout -> task
back to pending -> offer -> dial -> no answer -> timeout) had no cap.
"""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import new_test_user, TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestHuntCap(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tool = cls.env['connect.tool'].create({'name': 'Hunt cap line', 'adapter': 'twilio'})
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Hunt Cap Domain',
            'subdomain': 'huntcap',
        })
        cls.connect_user = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + 'huntcapa').id,
            'username': 'huntcapa', 'domain': cls.domain.id,
            'sip_enabled': False, 'client_enabled': True,
        })
        cls.agent = cls.env['connect.agent'].create({
            'connect_user_id': cls.connect_user.id,
        })
        # connect.agent.create seeds a voice channel_capacity row itself;
        # creating one here violates the (agent, channel) unique constraint.
        cls.queue = cls.env['connect.queue'].create({
            'name': 'Hunt Cap Q',
            'strategy': 'longest_idle',
            'max_wait_time': 300,
            'max_dial_attempts': 5,
            'overflow_action': 'hangup',
        })
        cls.env['connect.agent.queue'].create({
            'agent_id': cls.agent.id, 'queue_id': cls.queue.id,
        })

    def _task(self, **vals):
        """Create a task with the agent offline so create() does not dispatch."""
        base = {'queue_id': self.queue.id, 'caller_sid': 'CAhuntcap', 'tool_id': self.tool.id}
        base.update(vals)
        return self.env['connect.task'].create(base)

    # ------------------------------------------------------------------
    # _hunt_exhausted_reason
    # ------------------------------------------------------------------
    def test_fresh_task_is_not_exhausted(self):
        task = self._task()
        self.assertFalse(task._hunt_exhausted_reason())

    def test_max_attempts_trips_at_the_cap(self):
        task = self._task()
        task.dial_attempts = self.queue.max_dial_attempts - 1
        self.assertFalse(task._hunt_exhausted_reason())
        task.dial_attempts = self.queue.max_dial_attempts
        self.assertEqual(task._hunt_exhausted_reason(), 'max_attempts')

    def test_non_voice_tasks_are_never_capped(self):
        """Chat/SMS/email generate no dial legs and legitimately sit pending
        past max_wait_time — capping them would time out queued work."""
        email_queue = self.env['connect.queue'].create({
            'name': 'Hunt Cap Email Q',
            'task_channel': 'email',
            'max_wait_time': 300,
            'max_dial_attempts': 5,
        })
        old = fields.Datetime.now() - timedelta(seconds=3600)
        task = self.env['connect.task'].create({
            'queue_id': email_queue.id, 'entered_at': old,
        })
        task.dial_attempts = 99
        self.assertFalse(task._hunt_exhausted_reason())

    def test_max_attempts_zero_means_unlimited(self):
        self.queue.max_dial_attempts = 0
        task = self._task()
        task.dial_attempts = 10_000
        self.assertFalse(task._hunt_exhausted_reason())

    def test_max_duration_trips_on_wall_clock(self):
        """The ceiling is enforced here, not only in the caller's waitUrl.

        entered_at is immutable once set (fairness invariant I1), so the
        past timestamp goes in at create time.
        """
        old = fields.Datetime.now() - timedelta(
            seconds=self.queue.max_wait_time + 60)
        task = self._task(entered_at=old)
        self.assertEqual(task._hunt_exhausted_reason(), 'max_duration')

    def test_caller_gone_trips_on_terminal_caller_leg(self):
        task = self._task(caller_sid='CAhuntcap_gone')
        self.env['connect.channel'].create({
            'sid': 'CAhuntcap_gone', 'status': 'in-progress',
        })
        self.assertFalse(task._hunt_exhausted_reason())
        self.env['connect.channel'].search(
            [('sid', '=', 'CAhuntcap_gone')]).status = 'no-answer'
        task.invalidate_recordset()
        self.assertEqual(task._hunt_exhausted_reason(), 'caller_gone')

    # ------------------------------------------------------------------
    # _stop_exhausted_hunt
    # ------------------------------------------------------------------
    def test_stop_stamps_and_terminates(self):
        task = self._task()
        task.dial_attempts = self.queue.max_dial_attempts
        with patch.object(
                type(self.queue), '_push_twiml_to_call', return_value=True):
            self.assertTrue(task._stop_exhausted_hunt('max_attempts'))
        self.assertTrue(task.hunt_exhausted_at)
        self.assertEqual(task.hunt_exhausted_reason, 'max_attempts')
        self.assertEqual(task.state, 'timed_out')
        self.assertTrue(task.ended_at)

    def test_stop_is_idempotent(self):
        task = self._task()
        with patch.object(
                type(self.queue), '_push_twiml_to_call', return_value=True):
            self.assertTrue(task._stop_exhausted_hunt('max_attempts'))
            stamped = task.hunt_exhausted_at
            self.assertFalse(task._stop_exhausted_hunt('max_duration'))
        self.assertEqual(task.hunt_exhausted_at, stamped)
        self.assertEqual(task.hunt_exhausted_reason, 'max_attempts')

    def test_caller_gone_routes_to_abandon_not_overflow(self):
        """A caller who already hung up is an abandonment, so the SL
        short-abandon bookkeeping stays correct and no TwiML is pushed at a
        dead leg."""
        task = self._task(caller_sid='CAhuntcap_abandon')
        with patch.object(
                type(self.queue), '_push_twiml_to_call') as push:
            task._stop_exhausted_hunt('caller_gone')
        push.assert_not_called()
        self.assertEqual(task.state, 'abandoned')
        self.assertTrue(task.abandoned_at)

    # ------------------------------------------------------------------
    # Dispatcher guards
    # ------------------------------------------------------------------
    def test_dispatch_task_refuses_and_terminates_exhausted_hunt(self):
        task = self._task()
        task.dial_attempts = self.queue.max_dial_attempts
        with patch.object(
                type(self.queue), '_push_twiml_to_call', return_value=True):
            dispatched = self.env['connect.dispatcher'].dispatch_task(task)
        self.assertFalse(dispatched)
        self.assertTrue(task.hunt_exhausted_at)
        self.assertNotEqual(task.state, 'pending')

    def test_dispatch_task_refuses_already_stamped_task(self):
        """The stamp alone stops re-entry, so the overflow action never runs
        twice even if a racing redispatch arrives after termination."""
        task = self._task()
        task.sudo().write({
            'hunt_exhausted_at': fields.Datetime.now(),
            'hunt_exhausted_reason': 'max_attempts',
        })
        task.sudo().write({'state': 'pending'})
        with patch.object(
                type(self.queue), '_redirect_program') as overflow:
            dispatched = self.env['connect.dispatcher'].dispatch_task(task)
        self.assertFalse(dispatched)
        overflow.assert_not_called()

    def _ready_agent(self):
        """Bring the agent Ready. Always call AFTER creating the task —
        connect.task.create dispatches on the way out, so a Ready agent at
        create time produces an extra offer the assertions below don't
        expect."""
        self.agent.set_activity(
            self.env.ref('connect.activity_ready').id)

    def test_offer_reservation_refuses_exhausted_hunt(self):
        """The agent-pull path reaches _offer_reservation without passing
        through dispatch_task, so the cap is enforced there too."""
        task = self._task()
        self._ready_agent()
        task.dial_attempts = self.queue.max_dial_attempts
        before = len(task.reservation_ids)
        with patch.object(
                type(self.queue), '_push_twiml_to_call', return_value=True):
            offered = self.env['connect.dispatcher']._offer_reservation(
                task, self.agent)
        self.assertFalse(offered)
        self.assertEqual(len(task.reservation_ids), before)
        self.assertTrue(task.hunt_exhausted_at)

    def test_offer_increments_dial_attempts(self):
        task = self._task()
        self._ready_agent()
        self.assertEqual(task.dial_attempts, 0)
        with patch.object(
                type(self.env['connect.dispatcher']),
                '_dial_agent_for_reservation', return_value=True):
            self.env['connect.dispatcher']._offer_reservation(
                task, self.agent)
        self.assertEqual(task.dial_attempts, 1)
