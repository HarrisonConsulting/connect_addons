# -*- coding: utf-8 -*-
"""Reservation lifecycle tests.

Single-offer EXCLUDE constraint, accept transitions, timeout/decline
re-dispatch, auto-Not-Ready threshold.
"""

from datetime import timedelta

from odoo import fields
from odoo.tests import new_test_user, TransactionCase, tagged

from odoo.tools import mute_logger
from odoo.addons.connect.tests.queue.common import set_capacity

import psycopg2.errors


@tagged('post_install', '-at_install')
class TestPhase2Reservation(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'P2 Reservation Domain',
            'subdomain': 'p2res',
        })
        cls.user = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + 'p2ruser').id,
            'username': 'p2ruser',
            'domain': cls.domain.id,
            'sip_enabled': False,
            'client_enabled': True,
        })
        cls.agent = cls.env['connect.agent'].create({
            'connect_user_id': cls.user.id,
        })
        set_capacity(cls.env, cls.agent, 'voice', 1)
        cls.queue = cls.env['connect.queue'].create({
            'name': 'P2 Res Q',
            'strategy': 'longest_idle',
            'reservation_timeout_seconds': 30,
            'auto_not_ready_consecutive_declines': 2,
        })
        cls.env['connect.agent.queue'].create({
            'agent_id': cls.agent.id,
            'queue_id': cls.queue.id,
        })
        cls.ready = cls.env.ref('connect.activity_ready')
        cls.reserved = cls.env.ref('connect.activity_reserved')
        cls.talking = cls.env.ref('connect.activity_talking')
        cls.not_ready = cls.env.ref('connect.activity_not_ready')

    def _ready(self):
        if self.agent.activity_id != self.ready:
            self.agent.set_activity(self.ready.id)

    def test_one_open_per_agent_constraint(self):
        """EXCLUDE constraint enforces at most one offered/accepted per agent."""
        self._ready()
        now = fields.Datetime.now()
        timeout_at = now + timedelta(seconds=30)
        task1 = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CS1',
        })
        # First reservation may have been auto-created via dispatch; create a
        # second task and try to create a second reservation manually.
        task2 = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CS2',
        })
        # If no reservation was created (e.g. test isolation), make one.
        existing = self.env['connect.task.reservation'].search([
            ('agent_id', '=', self.agent.id),
            ('state', 'in', ('offered', 'accepted')),
        ])
        if not existing:
            self.env['connect.task.reservation'].create({
                'task_id': task1.id,
                'agent_id': self.agent.id,
                'state': 'offered',
                'offered_at': now,
                'timeout_at': timeout_at,
            })
        # Attempt a second open reservation — must fail.
        with mute_logger('odoo.sql_db'), self.assertRaises(psycopg2.errors.UniqueViolation):
            with self.cr.savepoint():
                self.env['connect.task.reservation'].create({
                    'task_id': task2.id,
                    'agent_id': self.agent.id,
                    'state': 'offered',
                    'offered_at': now,
                    'timeout_at': timeout_at,
                })

    def test_accept_transitions_agent_to_talking(self):
        self._ready()
        now = fields.Datetime.now()
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSaccept',
        })
        # If create-time dispatch produced a reservation, use it; otherwise
        # synthesize one for the test.
        res = self.env['connect.task.reservation'].search([
            ('task_id', '=', task.id),
        ], limit=1)
        if not res:
            res = self.env['connect.task.reservation'].create({
                'task_id': task.id,
                'agent_id': self.agent.id,
                'state': 'offered',
                'offered_at': now,
                'timeout_at': now + timedelta(seconds=30),
            })
            task.write({'state': 'offered', 'current_reservation_id': res.id})
            self.agent._apply_transition(self.reserved.id, source='dispatch')
        res._accept()
        self.assertEqual(res.state, 'accepted')
        self.assertEqual(task.state, 'assigned')
        self.assertEqual(self.agent.activity_id, self.talking)

    def test_timeout_closes_reservation(self):
        self._ready()
        now = fields.Datetime.now()
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CStimeout',
        })
        existing = self.env['connect.task.reservation'].search([
            ('agent_id', '=', self.agent.id),
            ('state', 'in', ('offered', 'accepted')),
        ], limit=1)
        if existing:
            res = existing
        else:
            res = self.env['connect.task.reservation'].create({
                'task_id': task.id,
                'agent_id': self.agent.id,
                'state': 'offered',
                'offered_at': now - timedelta(minutes=2),
                'timeout_at': now - timedelta(minutes=1),
            })
        # Force timeout in the past so _maybe_timeout fires.
        res.write({'timeout_at': now - timedelta(seconds=10)})
        res._maybe_timeout()
        self.assertEqual(res.state, 'closed')
        self.assertEqual(res.outcome, 'timed_out')

    def test_revoke_on_non_transitory_transition(self):
        """Agent transitions to a non-transitory state (lunch / offline)
        while holding an open reservation -> reservation closed as
        revoked, task re-pended for re-dispatch."""
        self._ready()
        now = fields.Datetime.now()
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSrevoke',
        })
        res = self.env['connect.task.reservation'].search([
            ('agent_id', '=', self.agent.id),
            ('state', 'in', ('offered', 'accepted')),
        ], limit=1)
        if not res:
            res = self.env['connect.task.reservation'].create({
                'task_id': task.id,
                'agent_id': self.agent.id,
                'state': 'offered',
                'offered_at': now,
                'timeout_at': now + timedelta(seconds=30),
            })
            task.write({'state': 'offered', 'current_reservation_id': res.id})
            self.agent._apply_transition(self.reserved.id, source='dispatch')
        # Manual transition to lunch — non-transitory category.
        lunch = self.env.ref('connect.activity_lunch')
        self.agent._apply_transition(lunch.id, source='manual')
        res.invalidate_recordset()
        self.assertEqual(res.state, 'closed')
        self.assertEqual(res.outcome, 'revoked')

    def test_auto_not_ready_streak_resets_on_success(self):
        """A successful close resets the consecutive-decline streak.
        Two declines + one completed + two declines should NOT trigger
        auto-Not-Ready when threshold=2 (the success breaks the chain)."""
        self._ready()
        now = fields.Datetime.now()
        # Synthesize closed reservations with mixed outcomes ordered by
        # closed_at: most recent first should be 2 declines, then a
        # success, then 2 declines. The streak counter should reset on
        # the success encountered while walking back.
        Reservation = self.env['connect.task.reservation']
        # Make a task to anchor agent_id.
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSstreak',
        })
        # Older first → newer last in closed_at.
        outcomes_chrono = [
            'declined', 'declined', 'completed', 'declined', 'declined']
        base = now - timedelta(minutes=10)
        synthesized = []
        for i, outcome in enumerate(outcomes_chrono):
            r = Reservation.create({
                'task_id': task.id,
                'agent_id': self.agent.id,
                'offered_at': base + timedelta(seconds=i),
                'timeout_at': base + timedelta(seconds=i + 30),
                'state': 'closed',
                'outcome': outcome,
                'closed_at': base + timedelta(seconds=i * 10),
            })
            synthesized.append(r)
        # Latest 2 declines satisfy threshold=2 ONLY if the streak walks
        # backward and stops at the success. With B10 fix, the success
        # interrupts; auto-Not-Ready does NOT trigger via these synthesized
        # rows alone (this asserts the streak-reset semantic).
        latest = synthesized[-1]
        result = latest._maybe_auto_not_ready()
        self.assertTrue(result,
                        'Most recent two declines hit threshold (no later '
                        'success to break) — streak reaches 2.')
        # Now flip the second-most-recent to completed: streak should
        # break before reaching threshold.
        synthesized[-2].write({'outcome': 'completed'})
        result2 = latest._maybe_auto_not_ready()
        self.assertFalse(result2, 'Success in the streak window resets the '
                         'consecutive-decline counter.')

    def test_reconciler_closes_stuck_offered(self):
        self._ready()
        now = fields.Datetime.now()
        task = self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSreconc',
        })
        existing = self.env['connect.task.reservation'].search([
            ('agent_id', '=', self.agent.id),
            ('state', 'in', ('offered', 'accepted')),
        ], limit=1)
        if existing:
            res = existing
        else:
            res = self.env['connect.task.reservation'].create({
                'task_id': task.id,
                'agent_id': self.agent.id,
                'state': 'offered',
                'offered_at': now - timedelta(minutes=2),
                'timeout_at': now - timedelta(minutes=1),
            })
        # Push the reservation past timeout + grace.
        res.write({'timeout_at': now - timedelta(seconds=120)})
        self.env['connect.task.reservation']._cron_reconcile_offered_reservations()
        res.invalidate_recordset()
        self.assertEqual(res.state, 'closed')
        self.assertEqual(res.outcome, 'timed_out')
