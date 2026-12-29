# -*- coding: utf-8 -*-
"""A carrier's signed reports about an agent's leg, sent to the running server.

The carrier module's test class says how it signs and posts a report. The
report is handled as the webhook user, whose rights are fewer than those of
the user the other queue tests run as.
"""
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from psycopg2.errors import SerializationFailure

from odoo import fields
from odoo.tests import new_test_user
from odoo.tests.test_cursor import TestCursor
from odoo.tools import mute_logger

QUEUE_LOG = 'odoo.addons.connect.models.queue'
NEVER_CONNECTED = ('busy', 'no-answer', 'failed', 'canceled')


class QueuedJob:
    """Stands for the queue job of RECORD and notes in JOBS what it would run."""

    def __init__(self, record, jobs):
        self.record, self.jobs = record, jobs

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.jobs.append((self.record, name))


class QueueLegReports:
    """Mixed into an HttpCase of a carrier module."""

    allow_inherited_tests_method = True
    PROVIDER = None
    # What the caller gets when every agent was tried, and the carrier actions that give it.
    OVERFLOW = 'voicemail'
    OVERFLOW_ACTIONS = ['redirect_leg']

    def report_leg(self, sid, status):
        """Post the signed status STATUS of leg SID. Returns the HTTP response."""
        raise NotImplementedError

    def set_up_carrier(self):
        """Store what the carrier needs to verify a report and to have an agent."""

    def report_join(self, sid, task):
        """Post the signed report that leg SID joined the room of TASK."""
        raise NotImplementedError

    def connect_user_values(self, login):
        """What a connect.user of this carrier needs besides its Odoo user."""
        return {}

    def setUp(self):
        super().setUp()
        self.set_up_carrier()
        self.ready = self.env.ref('connect.activity_ready')
        self.queue = self.env['connect.queue'].create({
            'name': 'Leg reports', 'task_channel': 'voice', 'strategy': 'longest_idle',
            'reservation_timeout_seconds': 30, 'redispatch_backoff_seconds': 0,
            'max_dial_attempts': 2, 'overflow_action': self.OVERFLOW})
        self.tool = self.env['connect.tool'].create({'name': 'Leg reports', 'adapter': self.PROVIDER})
        self.actions = []
        self.jobs = []
        self.startPatcher(patch.object(
            type(self.env['connect.task.reservation']), 'with_delay',
            lambda record, **_options: QueuedJob(record, self.jobs), create=True))
        self.after_commit = []
        self.startPatcher(patch.object(TestCursor, 'commit', self._commit()))
        self.startPatcher(patch.object(
            type(self.env['connect.carrier']), '_carrier_call', autospec=True, side_effect=self._act))
        # An offer is dialed by a queue job in production; here the test makes the leg.
        self.startPatcher(patch.object(
            type(self.env['connect.dispatcher']), '_dial_agent_for_reservation', return_value=True))

    def _commit(self):
        """A commit that keeps the work due after it, which a test cursor drops."""
        commit = TestCursor.commit

        def commit_and_keep(cursor):
            due = list(cursor.postcommit._funcs)
            commit(cursor)
            self.after_commit += due
        return commit_and_keep

    def _offer_after_commit(self):
        """Run the offers due since the last commit, and check that none failed."""
        due = [act for act in self.after_commit if act.__name__ == '_dispatch_after_commit']
        self.assertTrue(due, 'no offer is due for the agent who is Ready')
        self.after_commit.clear()
        with self.assertNoLogs(QUEUE_LOG, 'ERROR'):
            for act in due:
                act()
        self.env.invalidate_all()

    def _act(self, carrier, action, provider, *args, **kwargs):
        self.assertEqual(provider, self.PROVIDER)
        self.actions.append(action)
        if action == 'cancel_leg':
            return getattr(carrier, carrier._carrier_method(action, provider))(*args, **kwargs)
        return action == 'redirect_leg'

    def _agent(self, name, idle_minutes):
        login = name + uuid4().hex[:6]
        user = new_test_user(self.env, login=login, groups='base.group_user')
        connect_user = self.env['connect.user'].with_context(
            no_twilio_create=True, no_voicetel_create=True).create(
                {'user': user.id, **self.connect_user_values(login)})
        agent = self.env['connect.agent'].create({'connect_user_id': connect_user.id})
        self.env['connect.agent.queue'].create({'agent_id': agent.id, 'queue_id': self.queue.id})
        agent.set_activity(self.ready.id)
        agent.current_log_id.started_at = fields.Datetime.now() - timedelta(minutes=idle_minutes)
        return agent

    def _call(self):
        """A caller offered to the longer idle of the queue's two agents."""
        self.env['connect.agent.queue'].search([('queue_id', '=', self.queue.id)]).unlink()
        self.agents = self._agent('legone', 20) | self._agent('legtwo', 10)
        return self._caller()

    def _caller(self):
        sid = 'CA' + uuid4().hex
        self.env['connect.channel'].sudo().create({
            'sid': sid, 'status': 'in-progress', 'technical_direction': 'inbound'})
        return self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id, 'caller_sid': sid, 'caller_number': '+15550100', 'tool_id': self.tool.id})

    def _ring(self, task):
        """The leg that rings the agent TASK is offered to. Returns its reservation."""
        reservation = task.reservation_ids.filtered(lambda row: row.state == 'offered')
        self.assertEqual(len(reservation), 1, 'the caller is not offered to an agent')
        timeouts = [job.env.su for job, name in self.jobs if job == reservation and name == '_maybe_timeout']
        self.assertEqual(timeouts, [True], 'the offer is not timed out by the system')
        return self._leg(reservation)

    def _leg(self, reservation):
        task = reservation.task_id
        self.assertEqual(reservation.agent_id.activity_id.category, 'transitory')
        leg = self.env['connect.channel'].sudo().create({
            'sid': 'CA' + uuid4().hex, 'status': 'ringing', 'technical_direction': 'outbound-api',
            'is_queue_agent_dial': True, 'queue_entry_id': task.id, 'reservation_id': reservation.id,
            'called_pbx_user': reservation.agent_id.connect_user_id.id})
        reservation.agent_call_sid = leg.sid
        return reservation

    def _report(self, sid, status):
        """Report STATUS of leg SID, and check that the queue handled it without an error."""
        self.env.flush_all()
        with self.assertNoLogs(QUEUE_LOG, 'ERROR'):
            response = self.report_leg(sid, status)
        self.assertEqual(response.status_code, 200)
        self.env.invalidate_all()

    def test_an_agent_who_never_connects_is_ready_again_and_the_next_one_rings(self):
        for status in NEVER_CONNECTED:
            with self.subTest(status):
                task = self._call()
                first = self._ring(task)
                self._report(first.agent_call_sid, status)
                self.assertEqual(first.state, 'closed')
                self.assertEqual(first.agent_id.activity_id, self.ready)
                second = self._ring(task)
                self.assertEqual(first.agent_id | second.agent_id, self.agents)
                self.actions.clear()
                self._report(second.agent_call_sid, status)
                self.assertEqual(second.agent_id.activity_id, self.ready)
                self.assertFalse(task.reservation_ids.filtered(lambda row: row.state == 'offered'))
                self.assertTrue(task.hunt_exhausted_at)
                self.assertEqual([name for name in self.actions if name in (
                    'redirect_leg', 'originate_callback')], self.OVERFLOW_ACTIONS)
                self.assertEqual(bool(task.callback_pin), self.OVERFLOW == 'callback')

    def test_the_next_caller_rings_the_agent_whose_leg_ended(self):
        self.queue.max_dial_attempts = 1
        self.agents = self._agent('legone', 20)
        task, waiting = self._caller(), self._caller()
        self.assertEqual(waiting.state, 'pending')
        self._report(self._ring(task).agent_call_sid, 'busy')
        self._offer_after_commit()
        self.assertEqual(self._ring(waiting).agent_id, self.agents)

    def test_a_hang_up_offers_the_next_caller_and_that_offer_times_out(self):
        self.queue.max_dial_attempts = 1
        self.agents = self._agent('legone', 20)
        ahead, waiting = self._caller(), self._caller()
        self._ring(ahead)
        self._report(ahead.caller_sid, 'completed')
        self.assertEqual(ahead.state, 'abandoned')
        self._offer_after_commit()
        offer = self._ring(waiting)
        self.assertEqual(offer.agent_id, self.agents)
        self._time_out(offer)
        self.assertTrue(waiting.hunt_exhausted_at)

    def test_an_offer_timed_out_with_the_rights_of_the_webhook_user_is_closed(self):
        self.queue.max_dial_attempts = 1
        self._time_out(self._ring(self._call()))

    def _time_out(self, offer):
        """Run the timeout job of OFFER as one queued by the webhook user."""
        offer.timeout_at = fields.Datetime.now() - timedelta(seconds=1)
        with self.assertNoLogs(QUEUE_LOG, 'ERROR'):
            offer.with_user(self.env.ref('connect.user_connect_webhook'))._maybe_timeout()
        self.env.invalidate_all()
        self.assertEqual((offer.state, offer.outcome), ('closed', 'timed_out'))
        self.assertEqual(offer.agent_id.activity_id, self.ready)

    def test_a_waiting_caller_rings_an_agent_who_becomes_ready_on_their_screen(self):
        self.agents = self._agent('legone', 20)
        self.agents.logout()
        waiting = self._caller()
        self.assertEqual(waiting.state, 'pending')
        login = self.agents.user_id.login
        self.authenticate(login, login)
        self.env.flush_all()
        answer = self.make_jsonrpc_request(
            '/connect/queue/agent/set_activity', {'activity_id': self.ready.id})
        self.assertTrue(answer['success'], answer)
        self._offer_after_commit()
        self.assertEqual(self._ring(waiting).agent_id, self.agents)

    def test_an_agent_who_hangs_up_an_answered_call_wraps_up(self):
        task = self._call()
        reservation = self._ring(task)
        self.assertTrue(reservation._accept())
        self.assertEqual(reservation.agent_id.activity_id, self.env.ref('connect.activity_talking'))
        self._report(reservation.agent_call_sid, 'completed')
        self.assertEqual((reservation.state, reservation.outcome), ('closed', 'completed'))
        self.assertEqual(task.state, 'completed')
        self.assertEqual(reservation.agent_id.activity_id, self.env.ref('connect.activity_acw'))

    def test_a_concurrent_write_to_the_agent_reaches_the_server(self):
        """The server runs the report again; the agent is not left reserved."""
        for connected in (False, True):
            with self.subTest(connected=connected):
                task = self._call()
                reservation = self._ring(task)
                if connected:
                    reservation._accept()
                with patch.object(type(self.env['connect.agent']), '_apply_transition',
                                  side_effect=SerializationFailure()), \
                        self.assertRaises(SerializationFailure), self.env.cr.savepoint():
                    reservation._close('completed' if connected else 'declined')

    def test_an_accept_that_meets_a_concurrent_write_is_replayed(self):
        """The winner talks, the other agent is Ready again, and each carrier request is made once."""
        talking = self.env.ref('connect.activity_talking')
        self.queue.strategy = 'ring_all'
        agent_class = type(self.env['connect.agent'])
        apply_transition = agent_class._apply_transition
        for activity in (talking, self.ready):
            with self.subTest(activity.name):
                task = self._call()
                task._ensure_conference_name()
                winner, other = [self._leg(row) for row in task.reservation_ids]
                self.actions.clear()
                self.after_commit.clear()
                conflicts = []

                def conflict_once(agent, activity_id, *args, _conflicts=conflicts, _at=activity.id, **kwargs):
                    if activity_id == _at and not _conflicts:
                        _conflicts.append(agent.id)
                        agent.env.cr.execute(
                            "DO $$ BEGIN RAISE EXCEPTION 'conflict' USING ERRCODE = 'serialization_failure'; END $$")
                    return apply_transition(agent, activity_id, *args, **kwargs)

                self.env.flush_all()
                with patch.object(agent_class, '_apply_transition', conflict_once), \
                        mute_logger('odoo.sql_db'), self.assertNoLogs(QUEUE_LOG, 'ERROR'):
                    response = self.report_join(winner.agent_call_sid, task)
                self.assertEqual(response.status_code, 200)
                self.env.invalidate_all()
                self.assertTrue(conflicts)
                self.assertEqual((task.state, winner.state), ('assigned', 'accepted'))
                self.assertEqual(winner.agent_id.activity_id, talking)
                self.assertEqual((other.state, other.outcome), ('closed', 'revoked'))
                self.assertEqual(other.agent_id.activity_id, self.ready)
                self.assertEqual(self.actions.count('bridge_winner'), 1)
                carrier_work = [act for act in self.after_commit if act.__module__.startswith(
                    'odoo.addons.connect_%s.' % self.PROVIDER)]
                self.assertEqual(len(carrier_work), 1, 'the other leg is not ended exactly once')
