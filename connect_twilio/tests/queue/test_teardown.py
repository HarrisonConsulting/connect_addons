# -*- coding: utf-8 -*-
"""Connected-call teardown tests (v1.9.5).

Covers the production-critical gap where a CONNECTED (state='assigned')
per-conference voice call ended but the task was never finalized to
'completed' and the agent was left stuck in 'Talking' (busy,
can_be_assigned=False), silently wedging the whole queue.

Fixes under test:
  A. reservation._close finalizes the task + wraps the agent Talking -> ACW
     whenever the reservation had connected (prior_state == 'accepted'),
     regardless of which leg ended it.
  B. channel._close_reservation_for_caller_leg closes an ACCEPTED reservation
     as 'completed' (handled call), an OFFERED one as 'abandoned'.
  D. agent._reconcile_stuck_talking force-wraps an agent stranded in Talking
     with no open reservation past max_talk_seconds — but never a live call.

Hermetic: no real Twilio (connect.settings.get_client is patched where a dial
leg could be cancelled).
"""

from datetime import timedelta
from unittest.mock import patch

import psycopg2
from psycopg2 import errorcodes

from odoo import fields
from odoo.tests import new_test_user, TransactionCase, tagged


class _FakePgError(psycopg2.OperationalError):
    """psycopg2 ``OperationalError`` test double with a settable ``pgcode``.

    Real psycopg2 errors only carry a pgcode when raised by the driver;
    this shadows the attribute so the concurrency-retry path can be
    exercised deterministically. Mirrors
    connect/tests/test_concurrency_retry.py's fixture of the same name.
    """

    def __init__(self, pgcode, message='boom'):
        super().__init__(message)
        self._pgcode = pgcode

    @property
    def pgcode(self):
        return self._pgcode


@tagged('post_install', '-at_install')
class TestConnectedCallTeardown(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({
            'name': 'TD Q', 'task_channel': 'voice',
        })
        cls.Task = cls.env['connect.task'].sudo()
        cls.Res = cls.env['connect.task.reservation'].sudo()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True).create({
                'friendly_name': 'TD Domain', 'subdomain': 'tdq',
            })
        cls.talking = cls.env.ref('connect.activity_talking')
        cls.acw = cls.env.ref('connect.activity_acw')
        cls.ready = cls.env.ref('connect.activity_ready')
        cls.reserved = cls.env.ref('connect.activity_reserved')

    @classmethod
    def _make_agent(cls, username):
        # connect.user enforces an alphanumeric username; strip the test
        # labels' underscores so the agent fixtures create cleanly.
        user = cls.env['connect.user'].with_context(
            no_twilio_create=True).create({
                'user': new_test_user(cls.env, login='agent_' + username.replace('_', '')).id,
                'username': username.replace('_', ''),
                'domain': cls.domain.id,
                'sip_enabled': False,
                'client_enabled': True,
            })
        return cls.env['connect.agent'].create({'connect_user_id': user.id})

    def _connected(self, caller_sid, username):
        """Build a CONNECTED call: agent in Talking, task assigned, accepted
        reservation wired as current_reservation_id."""
        agent = self._make_agent(username)
        now = fields.Datetime.now()
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': caller_sid,
            'conference_name': f'task-x-{caller_sid}',
        })
        res = self.Res.create({
            'task_id': task.id, 'agent_id': agent.id,
            'state': 'accepted',
            'offered_at': now, 'accepted_at': now,
            'timeout_at': now + timedelta(seconds=30),
            'agent_call_sid': f'CA_agent_{caller_sid}',
        })
        task.write({'state': 'assigned', 'current_reservation_id': res.id})
        # Drive the agent into Talking like a real accept would.
        agent._apply_transition(self.talking.id, source='dispatch')
        self.assertEqual(agent.activity_id, self.talking)
        return agent, task, res

    # ------------------------------------------------------------------
    # Fix A + B — caller hangs up on a CONNECTED call = completion
    # ------------------------------------------------------------------
    def test_caller_hangup_connected_completes(self):
        agent, task, res = self._connected('CA_td_caller', 'td_caller')
        with patch.object(
                self.env['connect.settings'].__class__, 'get_client'):
            self.env['connect.channel']._close_reservation_for_caller_leg(
                'CA_td_caller')
        task.invalidate_recordset(['state', 'ended_at'])
        res.invalidate_recordset(['state', 'outcome'])
        self.assertEqual(task.state, 'completed')
        self.assertTrue(task.ended_at)
        self.assertEqual(res.state, 'closed')
        self.assertEqual(res.outcome, 'completed')
        # Agent wrapped OUT of Talking (ACW, which auto-advances to Ready).
        agent.invalidate_recordset(['activity_id'])
        self.assertNotEqual(agent.activity_id, self.talking)
        self.assertEqual(agent.activity_id, self.acw)

    # ------------------------------------------------------------------
    # Fix A — agent hangs up on a CONNECTED call = completion (now also
    # finalizes the task, unchanged ACW wrap)
    # ------------------------------------------------------------------
    def test_agent_hangup_connected_completes(self):
        agent, task, res = self._connected('CA_td_agent', 'td_agent')
        channel = self.env['connect.channel'].sudo().create({
            'sid': res.agent_call_sid, 'is_queue_agent_dial': True,
            'queue_entry_id': task.id, 'reservation_id': res.id,
        })
        with patch.object(
                self.env['connect.settings'].__class__, 'get_client'):
            self.env['connect.channel']._close_reservation_for_agent_leg(
                channel, 'completed')
        task.invalidate_recordset(['state', 'ended_at'])
        res.invalidate_recordset(['state', 'outcome'])
        self.assertEqual(task.state, 'completed')
        self.assertTrue(task.ended_at)
        self.assertEqual(res.outcome, 'completed')
        agent.invalidate_recordset(['activity_id'])
        self.assertEqual(agent.activity_id, self.acw)

    # ------------------------------------------------------------------
    # Fix B — offered caller-bail (caller hangs up before any accept)
    # ------------------------------------------------------------------
    def test_offered_caller_bail_abandons_not_completes(self):
        """Caller hangs up while an offer is still ringing.

        This used to close the reservation with outcome 'abandoned' and stop
        there, which was wrong twice over:

          - the TASK was left in 'offered'. Nothing re-examines an offered
            task, so it sat there until someone dragged it to Abandoned by
            hand, and its ring_all peers kept timing out and re-dispatching.
          - _close skips _cancel_dial_legs for 'abandoned' on the assumption
            that the call already happened and the legs are terminal. For an
            offer nobody answered that assumption is false, so the agent's
            phone kept ringing for a caller who had already hung up.

        The close now goes through task._abandon_while_holding, so the TASK
        is scored 'abandoned' (which is what the service-level reporting
        reads) and every open reservation is closed 'revoked', which does
        cancel the still-ringing legs and does not count against the agent.
        """
        agent = self._make_agent('td_bail')
        now = fields.Datetime.now()
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_td_bail',
        })
        res = self.Res.create({
            'task_id': task.id, 'agent_id': agent.id, 'state': 'offered',
            'offered_at': now, 'timeout_at': now + timedelta(seconds=30),
        })
        task.write({'state': 'offered', 'current_reservation_id': res.id})
        agent._apply_transition(self.reserved.id, source='dispatch')
        with patch.object(
                self.env['connect.settings'].__class__, 'get_client'):
            self.env['connect.channel']._close_reservation_for_caller_leg(
                'CA_td_bail')
        res.invalidate_recordset(['state', 'outcome'])
        task.invalidate_recordset(['state'])
        self.assertEqual(task.state, 'abandoned')
        self.assertEqual(res.state, 'closed')
        self.assertEqual(res.outcome, 'revoked')

    # ------------------------------------------------------------------
    # Regression — non-success OFFERED close still re-dispatches and does
    # NOT complete the task (prior_state=='offered' guard)
    # ------------------------------------------------------------------
    def test_timed_out_offered_close_does_not_complete(self):
        agent = self._make_agent('td_timeout')
        now = fields.Datetime.now()
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_td_timeout',
        })
        res = self.Res.create({
            'task_id': task.id, 'agent_id': agent.id, 'state': 'offered',
            'offered_at': now, 'timeout_at': now + timedelta(seconds=30),
        })
        task.write({'state': 'offered', 'current_reservation_id': res.id})
        agent._apply_transition(self.reserved.id, source='dispatch')
        with patch.object(
                self.env['connect.settings'].__class__, 'get_client'):
            res._close('timed_out')
        res.invalidate_recordset(['outcome'])
        task.invalidate_recordset(['state'])
        agent.invalidate_recordset(['activity_id'])
        self.assertEqual(res.outcome, 'timed_out')
        # Task was bumped back to pending for re-dispatch, never completed.
        self.assertNotEqual(task.state, 'completed')
        # Agent returned to Ready (transitory -> Ready), not stuck in Talking.
        self.assertEqual(agent.activity_id, self.ready)

    # ------------------------------------------------------------------
    # Fix E + B double-fire idempotency: callstatus + conference-end both
    # finalize the same connected call -> single completion, single wrap.
    # ------------------------------------------------------------------
    def test_double_finalize_is_idempotent(self):
        agent, task, res = self._connected('CA_td_dbl', 'td_dbl')
        with patch.object(
                self.env['connect.settings'].__class__, 'get_client'):
            # Signal 1: caller-leg callstatus.
            self.env['connect.channel']._close_reservation_for_caller_leg(
                'CA_td_dbl')
            # Signal 2: conference participant-leave fires the same close.
            self.env['connect.channel']._close_reservation_for_caller_leg(
                'CA_td_dbl')
        task.invalidate_recordset(['state'])
        res.invalidate_recordset(['state', 'outcome'])
        agent.invalidate_recordset(['activity_id'])
        self.assertEqual(task.state, 'completed')
        self.assertEqual(res.outcome, 'completed')
        self.assertEqual(agent.activity_id, self.acw)

    # ------------------------------------------------------------------
    # Fix D — stuck-Talking reconciler safety net
    # ------------------------------------------------------------------
    def test_reconciler_force_wraps_stuck_talking(self):
        agent = self._make_agent('td_stuck')
        agent._apply_transition(self.talking.id, source='dispatch')
        old = fields.Datetime.now() - timedelta(hours=5)
        agent.current_log_id.write({'started_at': old})
        agent.invalidate_recordset(['activity_changed_at'])
        self.env['connect.agent']._reconcile_stuck_talking()
        agent.invalidate_recordset(['activity_id'])
        self.assertNotEqual(agent.activity_id, self.talking)
        self.assertEqual(agent.activity_id, self.acw)

    def test_reconciler_skips_talking_with_open_reservation(self):
        agent, task, res = self._connected('CA_td_live', 'td_live')
        # Stale clock, but a live accepted reservation must protect the call.
        old = fields.Datetime.now() - timedelta(hours=5)
        agent.current_log_id.write({'started_at': old})
        agent.invalidate_recordset(['activity_changed_at'])
        self.env['connect.agent']._reconcile_stuck_talking()
        agent.invalidate_recordset(['activity_id'])
        self.assertEqual(agent.activity_id, self.talking,
                         'a live accepted reservation must never be wrapped')

    def test_reconciler_skips_talking_within_window(self):
        agent = self._make_agent('td_window')
        agent._apply_transition(self.talking.id, source='dispatch')
        # Fresh Talking (no backdating) is within max_talk_seconds.
        self.env['connect.agent']._reconcile_stuck_talking()
        agent.invalidate_recordset(['activity_id'])
        self.assertEqual(agent.activity_id, self.talking,
                         'a recent Talking call must not be force-wrapped')

    # ------------------------------------------------------------------
    # F-02 — a SerializationFailure from _close must propagate, not be
    # swallowed. Task 814 (2026-07-30) fired 50 dials at the same agent in
    # 2m31s because `_close_reservation_for_agent_leg` caught EVERY
    # exception from `res._close(outcome)` and returned, leaving the
    # reservation stuck 'offered' for the dispatcher to immediately
    # re-offer. `_close` deliberately flushes early so a concurrent update
    # surfaces as a retryable SerializationFailure (see
    # `connect.tools.concurrency.reraise_if_concurrency_retry`'s docstring); swallowing
    # it defeated the callstatus_webhook-level retry
    # (connect/controllers/twilio_webhooks.py) that would otherwise have
    # rescued it.
    # ------------------------------------------------------------------
    def test_close_on_agent_leg_failure_propagates_serialization_failure(self):
        agent, task, res = self._connected('CA_td_serfail', 'td_serfail')
        channel = self.env['connect.channel'].sudo().create({
            'sid': res.agent_call_sid, 'is_queue_agent_dial': True,
            'queue_entry_id': task.id, 'reservation_id': res.id,
        })
        with patch.object(
                type(self.Res), '_close',
                side_effect=_FakePgError(errorcodes.SERIALIZATION_FAILURE)):
            with self.assertRaises(psycopg2.OperationalError):
                self.env['connect.channel']._close_reservation_for_agent_leg(
                    channel, 'completed')

    def test_close_on_caller_leg_failure_propagates_serialization_failure(self):
        agent, task, res = self._connected('CA_td_serfail2', 'td_serfail2')
        with patch.object(
                type(self.Res), '_close',
                side_effect=_FakePgError(errorcodes.SERIALIZATION_FAILURE)):
            with self.assertRaises(psycopg2.OperationalError):
                self.env['connect.channel']._close_reservation_for_caller_leg(
                    'CA_td_serfail2')

    def test_close_on_agent_leg_swallows_genuine_error(self):
        """A non-concurrency failure must still be caught and logged, not
        propagate — only the retryable class re-raises."""
        agent, task, res = self._connected('CA_td_realbug', 'td_realbug')
        channel = self.env['connect.channel'].sudo().create({
            'sid': res.agent_call_sid, 'is_queue_agent_dial': True,
            'queue_entry_id': task.id, 'reservation_id': res.id,
        })
        with patch.object(
                type(self.Res), '_close', side_effect=ValueError('boom')):
            # Must not raise.
            self.env['connect.channel']._close_reservation_for_agent_leg(
                channel, 'completed')
