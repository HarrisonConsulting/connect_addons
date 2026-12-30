# -*- coding: utf-8 -*-
"""A caller stops holding: every open offer is withdrawn, no agent is blamed
for it, and an agent answering at that instant either wins or loses whole."""

import json
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import psycopg2.errors

from odoo import SUPERUSER_ID, api, fields
from odoo.modules.module import load_script
from odoo.modules.registry import DummyRLock, Registry
from odoo.sql_db import Cursor
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger
from odoo.tools.misc import file_path

from odoo.addons.connect.models.queue.agent import LOCK_NS, TASK_LOCK_NS
from odoo.addons.connect.tools import carrier as neutral

PROVIDER = 'stand-in'

# A test waiting for a lock its own process holds fails within this time.
LOCK_TIMEOUT = "SET LOCAL lock_timeout = '10s'"


def make_agents(env, tag):
    """Two agents, each with an Odoo user of their own."""
    agents = env['connect.agent']
    for number in range(2):
        login = '%s-%d' % (tag, number)
        odoo_user = env['res.users'].with_context(no_reset_password=True).create({
            'name': login, 'login': '%s@example.com' % login})
        connect_user = env['connect.user'].with_context(
            no_twilio_create=True, no_voicetel_create=True, default_client_enabled=False).create(
                {'user': odoo_user.id})
        agents += agents.create({'connect_user_id': connect_user.id})
    return agents


def make_call(env, tag, agents):
    """A caller past their queue's maximum wait, ringing `agents`."""
    queue = env['connect.queue'].create({
        'name': tag, 'task_channel': 'voice', 'strategy': 'ring_all',
        'max_wait_time': 30, 'overflow_action': 'voicemail',
        'auto_not_ready_consecutive_declines': 1,
    })
    now = fields.Datetime.now()
    # Created as offered, so nothing is dispatched to anyone else.
    task = env['connect.task'].create({
        'queue_id': queue.id, 'caller_sid': tag, 'caller_number': '+15550100',
        'state': 'offered', 'entered_at': now - timedelta(seconds=60)})
    task._ensure_conference_name()
    reserved = env.ref('connect.activity_reserved')
    for number, agent in enumerate(agents):
        agent._apply_transition(reserved.id)
        leg = '%s-leg-%d' % (tag, number)
        reservation = env['connect.task.reservation'].create({
            'task_id': task.id, 'agent_id': agent.id, 'offered_at': now,
            'timeout_at': now + timedelta(seconds=30), 'agent_call_sid': leg})
        env['connect.channel'].create({
            'sid': leg, 'status': 'ringing', 'is_queue_agent_dial': True,
            'queue_entry_id': task.id, 'reservation_id': reservation.id})
        task.current_reservation_id = reservation
    env.flush_all()
    return task


class OverflowCase(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env.cr.execute(LOCK_TIMEOUT)
        self.calls = []

        def carrier_call(carrier, capability, provider, *args):
            if not provider:
                raise ValueError('no carrier')
            self.calls.append((capability,) + args)
            if capability == 'hold_loop':
                return args[2]
            return self.answer(capability)

        for target, name, value in (
                ('connect.carrier', '_carrier_call', carrier_call),
                ('connect.task', '_carrier_provider', lambda task: PROVIDER),
                ('connect.dispatcher', 'dispatch_task', lambda *a, **k: False),
                ('connect.dispatcher', 'dispatch_for_agent', lambda *a, **k: False)):
            patcher = patch.object(type(self.env[target]), name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def answer(self, capability):
        return True

    def asked(self):
        """What the carrier was asked to do, in order."""
        return [call[0] for call in self.calls]


@tagged('post_install', '-at_install')
class TestOverflow(OverflowCase):

    def setUp(self):
        super().setUp()
        self.env = self.env(su=True)
        self.ready = self.env.ref('connect.activity_ready')
        self.task = make_call(self.env, 'OVF', make_agents(self.env, 'OVF'))
        self.queue = self.task.queue_id
        self.offers = self.task.reservation_ids

    def assertWithdrawn(self):
        self.assertEqual(self.offers.mapped('state'), ['closed'] * 2)
        self.assertEqual(self.offers.mapped('outcome'), ['revoked'] * 2)
        self.assertEqual(self.offers.agent_id.activity_id, self.ready)
        legs = [leg for call in self.calls if call[0] == 'cancel_leg'
                for leg in call[2].mapped('sid')]
        self.assertEqual(sorted(legs), ['OVF-leg-0', 'OVF-leg-1'])

    def test_overflow_stops_the_ringing_phones(self):
        """The caller is moved before any agent leg is ended, and a leg's
        later end is nobody's decline."""
        self.queue.on_hold(PROVIDER, self.task)
        self.assertEqual(self.task.state, 'timed_out')
        self.assertWithdrawn()
        self.assertEqual(self.asked(), [
            'redirect_leg', 'cancel_leg', 'cancel_leg', 'hold_loop'])
        Channel = self.env['connect.channel']
        for leg in Channel.search([('reservation_id', 'in', self.offers.ids)]):
            Channel._close_reservation_for_agent_leg(leg, 'completed')
        self.assertEqual(self.offers.mapped('outcome'), ['revoked'] * 2)
        self.assertEqual(self.offers.agent_id.activity_id, self.ready)

    def test_agent_who_joins_after_the_overflow_is_dropped_blameless(self):
        self.task._overflow()
        self.assertEqual(
            self.task._on_agent_joined(PROVIDER, 'OVF-leg-0', 'room'),
            'agent_dropped')
        self.assertEqual(self.task.state, 'timed_out')
        self.assertWithdrawn()

    def test_winner_whose_join_arrives_twice_stays_in_the_room(self):
        def join(leg):
            return self.task._on_agent_joined(PROVIDER, leg, 'room')

        self.assertEqual(join('OVF-leg-0'), 'agent_won')
        self.calls.clear()
        self.assertFalse(join('OVF-leg-0'))
        self.assertFalse(self.calls)
        self.assertEqual(join('OVF-leg-1'), 'agent_dropped')
        self.assertEqual(self.asked(), ['drop_loser'])

    def test_room_reference_follows_the_room_the_caller_is_in(self):
        """An earlier room's late end does not bring its reference back."""
        for kind, leg, room_ref, known in (
                ('room_started', 'OVF', 'room-1', 'room-1'),
                ('participant_joined', 'OVF', 'room-2', 'room-2'),
                ('participant_left', 'OVF-leg-1', 'room-1', 'room-2'),
                ('room_started', 'OVF', 'room-3', 'room-3')):
            self.task._on_room_event(PROVIDER, neutral.CarrierEvent(
                kind=kind, leg_ref=leg, room_ref=room_ref,
                room_name=self.task.conference_name))
            self.assertEqual(self.task.conference_sid, known)

    def test_accepted_caller_does_not_overflow(self):
        self.assertTrue(self.offers[0]._accept())
        self.calls.clear()
        self.assertFalse(self.task._overflow())
        self.assertEqual(self.task.state, 'assigned')
        self.assertEqual(self.offers[0].state, 'accepted')
        self.assertFalse(self.calls)

    def refuse_moves(self, outcome=False, leg_state=None):
        """The carrier answers every move with `outcome` (raised when it is an
        exception) and says the caller's leg is in `leg_state`."""
        def answer(capability):
            if capability == 'redirect_leg':
                self.task.caller_redirected_at = fields.Datetime.now()
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
            return leg_state if capability == 'leg_state' else True

        patcher = patch.object(self, 'answer', answer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assertStillHolding(self):
        self.assertEqual(self.task.state, 'offered')
        self.assertEqual(self.offers.mapped('state'), ['offered'] * 2)
        self.assertNotIn('cancel_leg', self.asked())

    def leave(self):
        """The room's report that the caller's leg left it."""
        return self.env['connect.task'].on_carrier_event(PROVIDER, neutral.CarrierEvent(
            kind='participant_left', leg_ref='OVF',
            room_name=self.task.conference_name))

    def test_agent_wins_a_caller_who_could_not_be_moved(self):
        self.queue.overflow_action = 'callback'
        self.refuse_moves()
        program = self.queue.on_hold(PROVIDER, self.task)
        self.assertEqual(program, (neutral.Pause(5), neutral.Redirect()))
        self.assertStillHolding()
        self.assertFalse(self.task.callback_pin)
        self.assertNotIn('originate_callback', self.asked())
        self.assertEqual(
            self.task._on_agent_joined(PROVIDER, 'OVF-leg-0', 'room'), 'agent_won')
        self.assertEqual(self.task.state, 'assigned')
        self.calls.clear()
        self.queue.on_hold(PROVIDER, self.task)
        self.assertEqual(self.asked(), ['hold_loop'])

    def test_caller_who_could_not_be_moved_is_moved_again(self):
        with patch.object(self, 'answer', side_effect=ValueError('carrier down')), \
                self.assertLogs(
                    'odoo.addons.connect.models.queue.carrier_events', 'ERROR') as logs:
            self.queue.on_hold(PROVIDER, self.task)
        self.assertIn('event=overflow_move_failed', logs.output[0])
        self.assertStillHolding()
        self.calls.clear()
        again = self.queue._admit_inbound_task('OVF')
        self.assertEqual(again, self.task, 'the caller is not queued twice')
        self.queue.on_hold(PROVIDER, again)
        self.assertEqual(self.asked()[0], 'redirect_leg')
        self.assertEqual(self.task.state, 'timed_out')
        self.assertFalse(self.task.overflow_move_failed_at)
        self.assertWithdrawn()

    def test_caller_who_was_moved_is_not_moved_again(self):
        self.queue.on_hold(PROVIDER, self.task)
        self.task.ended_at -= timedelta(seconds=60)
        self.calls.clear()
        program = self.queue.on_hold(PROVIDER, self.task)
        self.assertEqual(program, (neutral.Pause(5), neutral.Redirect()))
        self.assertEqual(self.asked(), ['hold_loop'])

    def assertCallbackPromised(self):
        self.assertEqual(self.task.state, 'timed_out')
        self.assertWithdrawn()
        self.assertTrue(self.task.callback_pin)
        self.assertEqual(self.asked().count('originate_callback'), 1)

    def test_unanswered_move_that_took_effect_ends_the_hold(self):
        """The carrier timed out but moved the caller, who leaves the room
        with a live leg: the agents stop ringing and nobody is abandoned."""
        self.refuse_moves(outcome=None)
        self.queue.on_hold(PROVIDER, self.task)
        self.assertStillHolding()
        self.assertEqual(self.leave(), 'timed_out')
        self.assertWithdrawn()
        self.assertEqual(self.asked().count('redirect_leg'), 1)

    def test_callback_promised_by_an_unanswered_move_is_kept(self):
        """The caller heard the promise out, and their leg has ended by the
        time anyone hears of it."""
        Channel = self.env['connect.channel']
        self.queue.overflow_action = 'callback'
        self.refuse_moves(outcome=None, leg_state='completed')
        for report in (self.leave,
                       lambda: Channel._close_reservation_for_caller_leg('OVF')):
            with self.subTest(report=report), self.env.cr.savepoint() as savepoint:
                self.calls.clear()
                self.queue.on_hold(PROVIDER, self.task)
                report()
                self.assertCallbackPromised()
                savepoint.rollback()

    def test_agent_who_joined_an_empty_room_is_let_go(self):
        """The agent accepted while the caller was hearing the promise."""
        Channel = self.env['connect.channel']
        self.queue.overflow_action = 'callback'
        for leg_state, report in (
                (None, self.leave), ('completed', self.leave),
                ('completed',
                 lambda: Channel._close_reservation_for_caller_leg('OVF'))):
            with self.subTest(leg_state=leg_state), \
                    self.env.cr.savepoint() as savepoint:
                self.calls.clear()
                self.refuse_moves(outcome=None, leg_state=leg_state)
                self.queue.on_hold(PROVIDER, self.task)
                self.assertEqual(self.task._on_agent_joined(
                    PROVIDER, 'OVF-leg-0', 'room'), 'agent_won')
                report()
                self.assertEqual(self.task.state, 'timed_out')
                self.assertFalse(self.task.assigned_agent_id)
                self.assertEqual(self.offers.mapped('outcome'), ['revoked'] * 2)
                self.assertIn('OVF-leg-0', [
                    leg for call in self.calls if call[0] == 'cancel_leg'
                    for leg in call[2].mapped('sid')])
                self.assertEqual(self.asked().count('originate_callback'), 1)
                savepoint.rollback()

    def test_caller_who_talked_after_an_unanswered_move_gets_no_callback(self):
        """Their leg can still read as live when the room reports them gone."""
        self.queue.overflow_action = 'callback'
        for leg_state in (None, 'completed'):
            with self.subTest(leg_state=leg_state), \
                    self.env.cr.savepoint() as savepoint:
                self.calls.clear()
                self.refuse_moves(outcome=None, leg_state=leg_state)
                self.queue.on_hold(PROVIDER, self.task)
                self.task._on_agent_joined(PROVIDER, 'OVF-leg-0', 'room')
                self.task.assigned_at -= timedelta(seconds=60)
                self.assertEqual(self.leave(), 'finished')
                self.assertEqual(self.task.state, 'completed')
                self.assertEqual(
                    self.task.assigned_agent_id, self.offers.filtered(
                        lambda offer: offer.outcome == 'completed').agent_id)
                self.assertTrue(self.task.assigned_agent_id)
                self.assertFalse(self.task.callback_pin)
                self.assertNotIn('originate_callback', self.asked())
                savepoint.rollback()

    def test_caller_who_hangs_up_after_a_failed_move_abandoned(self):
        self.refuse_moves(leg_state='completed')
        self.queue.on_hold(PROVIDER, self.task)
        self.assertEqual(self.leave(), 'abandoned')
        self.assertEqual(self.task.state, 'abandoned')
        self.assertWithdrawn()

    def test_exhausted_hunt_keeps_a_caller_who_could_not_be_moved(self):
        self.queue.max_wait_time = 0
        self.refuse_moves()
        self.assertTrue(self.task._stop_exhausted_hunt('max_attempts'))
        self.assertTrue(self.task.hunt_exhausted_at)
        self.assertStillHolding()
        self.calls.clear()
        self.queue.on_hold(PROVIDER, self.task)
        self.assertEqual(self.asked(), ['redirect_leg', 'hold_loop'])
        self.assertEqual(
            self.task._on_agent_joined(PROVIDER, 'OVF-leg-0', 'room'), 'agent_won')

    def test_exhausted_hunt_does_not_repeat_an_unconfirmed_move(self):
        self.refuse_moves()
        self.queue.on_hold(PROVIDER, self.task)
        self.task._stop_exhausted_hunt('max_duration')
        self.assertEqual(self.asked().count('redirect_leg'), 1)
        self.assertStillHolding()

    def test_exhausted_hunt_leaves_an_accepted_caller_alone(self):
        self.assertTrue(self.offers[0]._accept())
        self.calls.clear()
        self.task._stop_exhausted_hunt('max_attempts')
        self.assertEqual(self.task.state, 'assigned')
        self.assertEqual(self.offers[0].state, 'accepted')
        self.assertFalse(self.calls)

    def sweep(self, seconds=0):
        """Run the pending sweep as if `seconds` had passed since the move."""
        self.task.overflow_move_failed_at -= timedelta(seconds=seconds)
        with patch.object(type(self.env['ir.cron']), '_commit_progress',
                          return_value=60.0):
            self.env['connect.dispatcher']._cron_dispatch_pending_tasks()

    def test_sweep_moves_a_caller_whose_hold_request_was_lost(self):
        """The carrier answered too late, so the caller never asks again."""
        self.refuse_moves(outcome=None)
        self.queue.on_hold(PROVIDER, self.task)
        self.task._stop_exhausted_hunt('max_duration')
        self.calls.clear()
        self.sweep()
        self.assertFalse(self.calls)
        self.refuse_moves(outcome=True)
        self.sweep(61)
        self.assertEqual(self.asked()[:2], ['leg_state', 'redirect_leg'])
        self.assertEqual(self.task.state, 'timed_out')
        self.assertWithdrawn()

    def test_sweep_abandons_an_unmoved_caller_who_is_gone(self):
        """The hangup of a caller nobody could move was never reported."""
        self.refuse_moves()
        self.queue.on_hold(PROVIDER, self.task)
        for offer in self.offers:
            offer._close('revoked')
        self.calls.clear()
        with patch.object(self, 'answer', side_effect=ValueError('carrier down')), \
                mute_logger('odoo.addons.connect.models.queue.carrier_events'):
            self.sweep(61)
            self.assertEqual(self.task.state, 'pending')
            self.assertEqual(self.asked(), ['leg_state'])
            with self.env.cr.savepoint() as savepoint:
                self.sweep(3600)
                self.assertEqual(self.task.state, 'abandoned')
                savepoint.rollback()
        self.assertEqual(self.task.state, 'pending')
        self.refuse_moves(leg_state='completed')
        self.sweep()
        self.assertEqual(self.task.state, 'abandoned')

    def test_hold_request_names_the_carrier_of_a_task_without_one(self):
        with patch.object(type(self.task), '_carrier_provider', lambda task: False), \
                mute_logger('odoo.addons.connect.models.queue.carrier_events',
                            'odoo.addons.connect.models.queue.task_reservation'):
            self.task._stop_exhausted_hunt('max_attempts')
            self.assertStillHolding()
            self.queue.on_hold(PROVIDER, self.task)
        self.assertEqual(self.asked()[0], 'redirect_leg')
        self.assertEqual(self.task.state, 'timed_out')

    def offer_callback(self):
        """The queue decides to offer the holding caller a callback."""
        with patch.object(type(self.queue), '_hold_decision',
                          return_value='callback_offer'), \
                patch.object(type(self.env['connect.carrier']), 'carrier_capabilities',
                             return_value={'originate_callback': True}):
            return self.queue.on_hold(PROVIDER, self.task)

    def test_callback_is_offered_only_while_the_caller_holds(self):
        self.assertTrue(self.offers[0]._accept())
        self.task.callback_offer_eligible = True
        self.calls.clear()
        self.offer_callback()
        self.assertEqual(self.asked(), ['hold_loop'])
        self.assertEqual(self.calls[0][2], 'hold')
        self.assertTrue(self.task.callback_offer_eligible)
        with patch.object(type(self.queue), '_prompt_audio', return_value=True):
            self.assertEqual(self.queue._hold_decision(self.task), 'hold')

    def test_agent_who_accepts_during_the_callback_offer_keeps_the_caller(self):
        """The caller leaving the room for the offer ends no call."""
        self.refuse_moves(outcome=True)
        self.offer_callback()
        self.assertEqual(self.task.state, 'offered')
        self.assertTrue(self.offers[0]._accept())
        self.assertFalse(self.leave())
        self.assertEqual(self.task.state, 'assigned')
        self.assertEqual(self.offers[0].state, 'accepted')
        self.refuse_moves(leg_state='completed')
        self.assertEqual(self.leave(), 'finished')
        self.assertEqual(self.task.state, 'completed')

    def test_overflowed_caller_can_enter_the_queue_again(self):
        self.task._overflow()
        again = self.queue._admit_inbound_task('OVF', entering=True)
        self.assertNotEqual(again, self.task)
        self.assertEqual(again.state, 'pending')
        self.assertEqual(self.queue._admit_inbound_task('OVF'), again)

    def test_callback_overflow_ends_the_hold_and_keeps_the_pin(self):
        self.queue.overflow_action = 'callback'
        self.queue.on_hold(PROVIDER, self.task)
        self.assertEqual(self.task.state, 'timed_out')
        self.assertWithdrawn()
        self.assertEqual(self.asked().count('originate_callback'), 1)
        self.task.overflow_move_failed_at = fields.Datetime.now()
        rejoined = self.env['connect.task'].verify_pin_and_rejoin(
            self.task.callback_pin, '+15550100', call_sid='OVF-again')
        self.assertEqual(rejoined, self.task)
        self.assertFalse(self.task.overflow_move_failed_at)
        self.assertEqual(self.task.state, 'pending')

    def test_chosen_callback_stops_the_ringing_phones(self):
        program = self.queue.on_callback_choice(PROVIDER, self.task, '1')
        self.assertEqual(program[-1], neutral.Hangup())
        self.assertEqual(self.task.state, 'timed_out')
        self.assertWithdrawn()

    def test_callback_chosen_after_an_agent_accepted_joins_the_agent(self):
        self.assertTrue(self.offers[0]._accept())
        event = neutral.CarrierEvent(
            kind='gather_result', leg_ref='OVF', digits='1')
        self.assertEqual(
            self.env['connect.task']._task_for_event(event), self.task)
        program = self.queue.on_callback_choice(PROVIDER, self.task, '1')
        self.assertIsInstance(program[0], neutral.Park)
        self.assertEqual(program[0].room, self.task.conference_name)
        self.assertFalse(self.task.callback_pin)
        self.assertEqual(self.task.state, 'assigned')

    def test_migration_ends_callbacks_left_pending(self):
        migration = load_script(
            file_path('connect/migrations/19.0.5.4.1/post-migrate.py'),
            'connect_pending_callbacks')
        stopped = fields.Datetime.now() - timedelta(hours=1)
        left, unstopped, rejoined, ringing = self.env['connect.task'].create([{
            'queue_id': self.queue.id, 'caller_sid': 'OVF-%s' % name,
            'state': 'pending', 'callback_requested': True} for name in 'abcd'])
        (left + ringing).hunt_exhausted_at = stopped
        unstopped.callback_sent_at = stopped
        rejoined.callback_requested = False
        self.offers[0].task_id = ringing
        for _run in range(2):
            self.env.flush_all()
            migration.migrate(self.env.cr, '19.0.5.4.0')
            self.env.invalidate_all()
            self.assertEqual(
                (left + unstopped + rejoined + ringing).mapped('state'),
                ['timed_out', 'timed_out', 'pending', 'pending'])
            self.assertEqual((left + unstopped).mapped('ended_at'), [stopped] * 2)

    def test_dashboard_graph_counts_every_ended_call(self):
        """entered_at never changes, so each call is created in the window."""
        queue = self.env['connect.queue'].create(
            {'name': 'OVF graph', 'task_channel': 'voice'})
        entered = fields.Datetime.now() - timedelta(minutes=20)
        for state in ('completed', 'abandoned', 'timed_out', 'failed'):
            self.env['connect.task'].create({
                'queue_id': queue.id, 'state': state, 'entered_at': entered})
        points = json.loads(queue.kanban_dashboard_graph)[0]['values']
        self.assertEqual(sum(point['value'] for point in points), 4)

    def test_ended_task_cannot_be_accepted(self):
        """An offer that outlived its task ends as revoked, not as a decline."""
        offer = self.offers[0]
        for state in ('abandoned', 'timed_out', 'completed', 'failed'):
            with self.subTest(state=state):
                self.task.write({'state': state})
                offer.write({'state': 'offered', 'outcome': False})
                self.assertFalse(offer._accept())
                self.assertEqual(self.task.state, state)
                self.assertFalse(self.task.assigned_agent_id)
                self.assertEqual((offer.state, offer.outcome), ('closed', 'revoked'))
                self.assertEqual(offer.agent_id.activity_id, self.ready)

    @contextmanager
    def advisory_locks(self):
        """The (namespace, id) of every advisory lock waited for, in order."""
        locks = []
        execute = Cursor.execute

        def spy(cursor, query, params=None, log_exceptions=True):
            if 'pg_advisory_xact_lock' in str(query) and params:
                locks.append(tuple(params))
            return execute(cursor, query, params, log_exceptions=log_exceptions)

        with patch.object(Cursor, 'execute', spy):
            yield locks

    def test_accept_locks_the_task_before_the_agent(self):
        with self.advisory_locks() as locks:
            self.offers[0]._accept()
        self.assertEqual(locks[:2], [
            (TASK_LOCK_NS, self.task.id), (LOCK_NS, self.offers[0].agent_id.id)])

    def test_agent_who_walks_off_locks_the_task_before_themselves(self):
        offer = self.offers[0]
        with self.advisory_locks() as locks:
            offer.agent_id._apply_transition(
                self.env.ref('connect.activity_offline').id, allow_no_reason=True)
        self.assertEqual(locks[:2], [
            (TASK_LOCK_NS, self.task.id), (LOCK_NS, offer.agent_id.id)])
        self.assertEqual((offer.state, offer.outcome), ('closed', 'revoked'))

    def test_ready_agent_passes_over_a_call_someone_is_deciding(self):
        """Neither a call another worker has locked nor one whose hunt has
        stopped keeps the agent from the next caller."""
        agent = self.offers[0].agent_id
        agent._apply_transition(self.ready.id)
        self.env['connect.agent.queue'].create(
            {'agent_id': agent.id, 'queue_id': self.queue.id})
        stopped, decided, following = self.env['connect.task'].create([{
            'queue_id': self.queue.id, 'caller_sid': 'OVF-%d' % number,
            'state': 'pending',
            'entered_at': fields.Datetime.now() - timedelta(seconds=seconds),
        } for number, seconds in ((1, 90), (2, 60), (3, 10))])
        stopped.hunt_exhausted_at = fields.Datetime.now()
        self.env.flush_all()
        Dispatcher = self.env['connect.dispatcher']
        offered = []
        for name, value in (
                ('_agent_eligible_for_task', lambda *a, **k: True),
                ('_has_capacity', lambda *a, **k: True),
                ('_offer_reservation',
                 lambda _self, task, agent, **k: bool(offered.append(task.id)) or True)):
            patcher = patch.object(type(Dispatcher), name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        def pull():
            # The class attribute is stubbed; the one below it is the engine's.
            return super(type(Dispatcher), Dispatcher).dispatch_for_agent(agent)

        with self.registry.cursor() as other:
            other.execute(LOCK_TIMEOUT)
            other.execute('SELECT pg_advisory_xact_lock(%s, %s)',
                          (TASK_LOCK_NS, decided.id))
            self.assertTrue(pull())
        self.assertEqual(offered, [following.id])
        with self.advisory_locks() as locks:
            self.assertTrue(pull())
        self.assertEqual(offered, [following.id, decided.id])
        self.assertEqual(locks, [(LOCK_NS, agent.id)], 'no task lock is waited for')


@tagged('post_install', '-at_install')
class TestOverflowRace(OverflowCase):
    """Two workers, each with its own transaction, on one committed caller."""

    TAG = 'OVFRACE'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with cls.committed() as env:
            cls.agent_ids = make_agents(env, cls.TAG).ids
        cls.addClassCleanup(cls._remove_agents)

    def setUp(self):
        super().setUp()
        # The suite holds the registry lock, which a second worker needs.
        patcher = patch.object(Registry, '_lock', DummyRLock())
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.committed() as env:
            self.task_id = make_call(
                env, self.TAG, env['connect.agent'].browse(self.agent_ids)).id
        self.addCleanup(self._remove_call)

    @classmethod
    @contextmanager
    def committed(cls):
        with cls.registry.cursor() as cr:
            cr.execute(LOCK_TIMEOUT)
            yield api.Environment(cr, SUPERUSER_ID, {})

    @classmethod
    def _remove_agents(cls):
        with cls.committed() as env:
            agents = env['connect.agent'].browse(cls.agent_ids)
            connect_users = agents.connect_user_id
            users = connect_users.user
            agents.unlink()
            connect_users.with_context(
                no_twilio_create=True, no_voicetel_create=True).unlink()
            users.unlink()

    def _remove_call(self):
        with self.committed() as env:
            tasks = env['connect.task'].search([('caller_sid', '=', self.TAG)])
            queue = tasks.queue_id
            env['connect.channel'].search(
                [('queue_entry_id', 'in', tasks.ids)]).unlink()
            tasks.unlink()
            queue.unlink()

    @contextmanager
    def worker(self):
        with self.committed() as env:
            env.cr.execute("SET LOCAL statement_timeout = '20s'")
            yield env['connect.task'].browse(self.task_id)

    def hold(self, task):
        """The caller's hold request, held past the queue's maximum wait."""
        queue = task.queue_id
        return queue.on_hold(PROVIDER, queue._admit_inbound_task(self.TAG))

    def join(self, task):
        """The room's report that the first agent's leg joined."""
        return task._on_agent_joined(PROVIDER, self.TAG + '-leg-0', 'room')

    def race(self, first, second):
        """`second` reads the caller while they still hold, then acts while
        `first` is deciding. Its request is replayed the way the HTTP layer
        replays it. Returns both results and how often `second` was refused.
        """
        result, refused, broken, pid = [], [], [], []
        started, go = threading.Event(), threading.Event()

        def request():
            with self.worker() as task:
                if not refused:
                    self.assertEqual(task.state, 'offered')
                task.env.cr.execute('SELECT pg_backend_pid()')
                pid[:] = task.env.cr.fetchone()
                started.set()
                go.wait(20)
                result.append(second(task))

        def run():
            try:
                while not result:
                    try:
                        request()
                    except psycopg2.errors.SerializationFailure as exc:
                        refused.append(type(exc).__name__)
                        result.clear()
                        if len(refused) > 3:
                            raise
            except Exception as exc:
                broken.append(exc)
                started.set()

        thread = threading.Thread(target=run, daemon=True)
        with mute_logger('odoo.sql_db'):
            thread.start()
            self.assertTrue(started.wait(20))
            self.assertFalse(broken)
            with self.worker() as task:
                won = first(task)
                task.env.flush_all()
                go.set()
                self._await_blocked(pid[0])
                before = len(self.calls)
            thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertFalse(broken)
        return won, result[-1], refused, self.calls[before:]

    def _await_blocked(self, pid):
        """Return once backend `pid` waits for a lock."""
        with self.committed() as env:
            cr = env.cr
            for _attempt in range(200):
                cr.execute('SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted',
                           (pid,))
                if cr.fetchone():
                    return
                time.sleep(0.05)
        self.fail('the second worker never waited for the first')

    def outcome(self):
        with self.worker() as task:
            return (task.state, sorted(
                (offer.outcome or offer.state, offer.agent_id.activity_id.id)
                for offer in task.reservation_ids))

    def test_overflow_wins_over_a_simultaneous_answer(self):
        _won, joined, refused, late = self.race(self.hold, self.join)
        self.assertEqual(refused, ['SerializationFailure'])
        self.assertEqual(joined, 'agent_dropped')
        self.assertEqual([call[0] for call in late], ['drop_loser'])
        ready = self.env.ref('connect.activity_ready').id
        self.assertEqual(self.outcome(), (
            'timed_out', [('revoked', ready), ('revoked', ready)]))
        self.assertEqual(self.asked().count('redirect_leg'), 1)

    def test_answer_wins_over_a_simultaneous_overflow(self):
        """The caller is never moved away from the agent who has them."""
        joined, _program, refused, late = self.race(self.join, self.hold)
        self.assertEqual(joined, 'agent_won')
        self.assertEqual(refused, ['SerializationFailure'])
        self.assertEqual([(call[0], call[2]) for call in late],
                         [('hold_loop', 'hold')])
        self.assertNotIn('redirect_leg', self.asked())
        self.assertEqual(self.outcome(), ('assigned', sorted([
            ('accepted', self.env.ref('connect.activity_talking').id),
            ('revoked', self.env.ref('connect.activity_ready').id)])))

    def test_answer_wins_when_a_simultaneous_overflow_cannot_move(self):
        """The agent who answers during a move that fails has the caller."""
        with patch.object(self, 'answer', lambda capability: capability != 'redirect_leg'):
            _program, joined, refused, late = self.race(self.hold, self.join)
        self.assertEqual(joined, 'agent_won')
        self.assertEqual(refused, ['SerializationFailure'])
        self.assertEqual([call[0] for call in late], ['cancel_leg', 'bridge_winner'])
        self.assertEqual(self.outcome(), ('assigned', sorted([
            ('accepted', self.env.ref('connect.activity_talking').id),
            ('revoked', self.env.ref('connect.activity_ready').id)])))

    def test_two_overflows_move_the_caller_once(self):
        _first, _second, refused, late = self.race(self.hold, self.hold)
        self.assertEqual(refused, ['SerializationFailure'])
        self.assertEqual([call[0] for call in late], ['hold_loop'])
        self.assertEqual(self.outcome()[0], 'timed_out')
        with self.worker() as task:
            self.assertEqual(task.search_count(
                [('caller_sid', '=', self.TAG)]), 1)
