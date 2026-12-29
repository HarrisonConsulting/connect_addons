# -*- coding: utf-8 -*-
"""Regression coverage for the ACD/queue live-test defect report
(queue engine): reservation accept loop, ring_all fan-out,
first-accept-wins + sibling revocation, idempotent close, the
_get_db_uuid_short dead-import fix, and schedule-timezone hardening.

Twilio is never contacted: tasks are built with no_twilio_create and the
deferred dial is a queue_job that does not run inline in the test cursor,
so _offer_reservation creates the reservation rows without an HTTP call.
"""

from datetime import timedelta

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import new_test_user, TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestACDDefects(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'P6 ACD Domain',
            'subdomain': 'p6acd',
        })
        cls.ready = cls.env.ref('connect.activity_ready')
        cls.reserved = cls.env.ref('connect.activity_reserved')
        cls.talking = cls.env.ref('connect.activity_talking')

    def _make_agent(self, username):
        user = self.env['connect.user'].with_context(
            no_twilio_create=True).create({
                'user': new_test_user(self.env, login='agent_' + username).id,
                'username': username,
                'domain': self.domain.id,
                'sip_enabled': False,
                'client_enabled': True,
            })
        agent = self.env['connect.agent'].create({
            'connect_user_id': user.id,
        })
        # connect.agent auto-seeds a voice capacity on create; ensure it is
        # present at max_concurrent=1 without duplicating it (the
        # (agent, channel) unique constraint would otherwise fire).
        cap = agent.channel_capacity_ids.filtered(
            lambda c: c.channel == 'voice')
        if cap:
            cap.write({'max_concurrent': 1})
        else:
            self.env['connect.agent.channel.capacity'].create({
                'agent_id': agent.id,
                'channel': 'voice',
                'max_concurrent': 1,
            })
        return agent

    def _enroll(self, agent, queue):
        self.env['connect.agent.queue'].create({
            'agent_id': agent.id,
            'queue_id': queue.id,
        })

    def _set_ready(self, agent):
        if agent.activity_id != self.ready:
            agent.set_activity(self.ready.id)

    # ------------------------------------------------------------------
    # #4 — dead import: _get_db_uuid_short must resolve from log_utils
    # ------------------------------------------------------------------
    def test_db_uuid_short_resolves(self):
        from odoo.addons.connect.models.queue.log_utils import (
            _get_db_uuid_short)
        short = _get_db_uuid_short(self.env)
        self.assertTrue(short)
        self.assertNotEqual(
            short, 'unknown',
            'database.uuid should resolve to a real 8-hex short, proving '
            'the import is no longer dead (was: from .queue_entry import ...)')
        self.assertEqual(len(short), 8)

    # ------------------------------------------------------------------
    # #6 — ring_all fans out a parallel offer to every eligible agent
    # ------------------------------------------------------------------
    def test_ring_all_fans_out_to_all_agents(self):
        queue = self.env['connect.queue'].create({
            'name': 'P6 RingAll Q',
            'strategy': 'ring_all',
            'reservation_timeout_seconds': 30,
        })
        a1 = self._make_agent('p6ra1')
        a2 = self._make_agent('p6ra2')
        self._enroll(a1, queue)
        self._enroll(a2, queue)
        self._set_ready(a1)
        self._set_ready(a2)

        task = self.env['connect.task'].with_context(
            no_twilio_create=True).create({
                'queue_id': queue.id,
                'caller_sid': 'CSringall',
            })
        res = self.env['connect.task.reservation'].search([
            ('task_id', '=', task.id),
            ('state', '=', 'offered'),
        ])
        self.assertEqual(
            len(res), 2,
            'ring_all must offer in parallel to BOTH ready agents, not '
            'degrade to a single longest_idle offer')
        self.assertEqual(set(res.mapped('agent_id')), {a1, a2})

    # ------------------------------------------------------------------
    # #2/#6 — first-accept-wins claims the task and revokes the siblings
    # ------------------------------------------------------------------
    def test_first_accept_wins_revokes_siblings(self):
        queue = self.env['connect.queue'].create({
            'name': 'P6 Winner Q',
            'strategy': 'ring_all',
            'reservation_timeout_seconds': 30,
        })
        a1 = self._make_agent('p6win1')
        a2 = self._make_agent('p6win2')
        self._enroll(a1, queue)
        self._enroll(a2, queue)
        self._set_ready(a1)
        self._set_ready(a2)
        task = self.env['connect.task'].with_context(
            no_twilio_create=True).create({
                'queue_id': queue.id,
                'caller_sid': 'CSwin',
            })
        res = self.env['connect.task.reservation'].search([
            ('task_id', '=', task.id), ('state', '=', 'offered')])
        self.assertEqual(len(res), 2)
        winner = res[0]
        loser = res[1]

        self.assertTrue(winner._accept(), 'first accept must win')
        winner.invalidate_recordset(['state'])
        loser.invalidate_recordset(['state', 'outcome'])
        task.invalidate_recordset(['state', 'assigned_agent_id'])

        self.assertEqual(winner.state, 'accepted')
        self.assertEqual(task.state, 'assigned')
        self.assertEqual(task.assigned_agent_id, winner.agent_id)
        self.assertEqual(
            loser.state, 'closed',
            'losing reservation must be revoked when a sibling wins')
        self.assertEqual(
            loser.outcome, 'revoked',
            "loser outcome must be 'revoked' (NOT declined/timed_out) so it "
            'never feeds auto-Not-Ready')
        # A late accept on the already-revoked loser is a no-op.
        self.assertFalse(loser._accept())

    def test_accept_lost_race_when_task_already_assigned(self):
        """An offered reservation whose task was claimed by another agent
        must lose the atomic race (return False, agent NOT pushed to
        Talking)."""
        queue = self.env['connect.queue'].create({
            'name': 'P6 Race Q',
            'strategy': 'longest_idle',
            'reservation_timeout_seconds': 30,
        })
        agent = self._make_agent('p6race')
        self._enroll(agent, queue)
        self._set_ready(agent)
        now = fields.Datetime.now()
        task = self.env['connect.task'].with_context(
            no_twilio_create=True).create({
                'queue_id': queue.id,
                'caller_sid': 'CSrace',
            })
        res = self.env['connect.task.reservation'].search([
            ('task_id', '=', task.id), ('state', '=', 'offered')], limit=1)
        self.assertTrue(res)
        # Simulate the task already being claimed out-of-band. Flush first
        # so no pending ORM state write is sitting behind our raw UPDATE.
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE connect_task SET state='assigned' WHERE id=%s",
            (task.id,))
        task.invalidate_recordset(['state'])
        self.assertFalse(
            res._accept(),
            'accept must lose the race when the task is already assigned')
        res.invalidate_recordset(['state'])
        self.assertEqual(res.state, 'offered',
                         'a lost-race accept must not mutate the reservation')

    # ------------------------------------------------------------------
    # #5 — close is idempotent (two leg callbacks cannot double-close)
    # ------------------------------------------------------------------
    def test_close_is_idempotent(self):
        queue = self.env['connect.queue'].create({
            'name': 'P6 Close Q',
            'strategy': 'longest_idle',
            'reservation_timeout_seconds': 30,
        })
        agent = self._make_agent('p6close')
        self._enroll(agent, queue)
        self._set_ready(agent)
        task = self.env['connect.task'].with_context(
            no_twilio_create=True).create({
                'queue_id': queue.id,
                'caller_sid': 'CSclose',
            })
        res = self.env['connect.task.reservation'].search([
            ('task_id', '=', task.id), ('state', '=', 'offered')], limit=1)
        self.assertTrue(res)
        self.assertTrue(res._close('timed_out'))
        res.invalidate_recordset(['state'])
        self.assertEqual(res.state, 'closed')
        # Second close (e.g. the second dial leg's terminal callback) no-ops.
        self.assertFalse(res._close('declined'))
        res.invalidate_recordset(['outcome'])
        self.assertEqual(res.outcome, 'timed_out',
                         'a second close must not overwrite the outcome')

    # ------------------------------------------------------------------
    # #3/#5 — agent-leg channels are linked to the reservation
    # ------------------------------------------------------------------
    def test_cancel_dial_legs_resolves_linked_channels(self):
        """_cancel_dial_legs must find every leg by reservation_id. With no
        Twilio client configured it degrades gracefully (no raise)."""
        queue = self.env['connect.queue'].create({
            'name': 'P6 Legs Q',
            'strategy': 'longest_idle',
        })
        agent = self._make_agent('p6legs')
        now = fields.Datetime.now()
        task = self.env['connect.task'].with_context(
            no_twilio_create=True).create({
                'queue_id': queue.id, 'caller_sid': 'CSlegs', 'state': 'pending',
            })
        res = self.env['connect.task.reservation'].create({
            'task_id': task.id,
            'agent_id': agent.id,
            'offered_at': now,
            'timeout_at': now + timedelta(seconds=30),
        })
        for sid in ('CAleg_sip', 'CAleg_client'):
            self.env['connect.channel'].create({
                'sid': sid,
                'is_queue_agent_dial': True,
                'reservation_id': res.id,
                'status': 'ringing',
            })
        linked = self.env['connect.channel'].search([
            ('reservation_id', '=', res.id)])
        self.assertEqual(len(linked), 2,
                         'both dial legs must be linked to the reservation')
        # Must not raise even without a Twilio client.
        res._cancel_dial_legs()

    # ------------------------------------------------------------------
    # #8 — schedule timezone validation + fail-open
    # ------------------------------------------------------------------
    def test_schedule_timezone_constraint_rejects_typo(self):
        queue = self.env['connect.queue'].create({'name': 'P6 Sched Q'})
        with self.assertRaises(ValidationError):
            self.env['connect.queue.schedule'].create({
                'name': 'Bad TZ',
                'queue_id': queue.id,
                'timezone': 'CTC',  # the live-test typo
            })

    def test_schedule_timezone_constraint_accepts_iana(self):
        queue = self.env['connect.queue'].create({'name': 'P6 Sched Q2'})
        sched = self.env['connect.queue.schedule'].create({
            'name': 'Good TZ',
            'queue_id': queue.id,
            'timezone': 'America/New_York',
        })
        self.assertTrue(sched)

    def test_is_open_fails_open_on_unknown_tz(self):
        """An invalid timezone injected out-of-band (bypassing the
        constraint, e.g. a DB restore) must NOT silently evaluate in UTC and
        close the queue — is_open fails OPEN with an ERROR."""
        queue = self.env['connect.queue'].create({'name': 'P6 FailOpen Q'})
        sched = self.env['connect.queue.schedule'].create({
            'name': 'FailOpen Sched',
            'queue_id': queue.id,
            'timezone': 'UTC',
        })
        # A period that would NOT match now() if evaluated, so a wrong
        # "closed" answer is distinguishable from the fail-open "open".
        self.env['connect.queue.schedule.period'].create({
            'schedule_id': sched.id,
            'day_of_week': '0',
            'start_time': 0.0,
            'end_time': 0.5,
        })
        # Inject a bad tz directly, bypassing the ORM constraint.
        self.env.cr.execute(
            "UPDATE connect_queue_schedule SET timezone='CTC' WHERE id=%s",
            (sched.id,))
        sched.invalidate_recordset(['timezone'])
        self.assertTrue(
            queue.is_open(),
            'unknown tz must fail OPEN, not silently apply UTC and close')
