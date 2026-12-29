# -*- coding: utf-8 -*-
"""Advisory-lock ordering regression tests (B-06 / F-04).

The abandon path (``task._abandon_while_holding``) and the reservation
close path (``task_reservation._close``) acquire two advisory-lock
namespaces plus the shared ``connect_task`` row. When the two paths took
them in opposite orders, Postgres resolved the cycle with 40P01
(production ``event=revoke_on_abandon_failed`` deadlocks):

    abandon: TASK advisory -> connect_task row -> AGENT advisory
    close:   AGENT advisory -> connect_task row

The module rule (documented next to the namespace constants in
``models/agent.py``) is a single global order:

    TASK_LOCK_NS -> LOCK_NS (ascending agent_id) -> rows

These tests spy on ``Cursor.execute``, record every
``pg_advisory_xact_lock(ns, key)`` issued while driving each path, and
assert the FIRST-acquisition sequence is non-decreasing under the sort
key ``(0 if ns == TASK_LOCK_NS else 1, key)``. Re-acquisitions of a lock
already held by the same transaction are granted immediately by Postgres
and cannot deadlock, so they are excluded before the ordering check.
"""

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.sql_db import Cursor
from odoo.tests import new_test_user, TransactionCase, tagged

from odoo.addons.connect.models.queue.agent import LOCK_NS, TASK_LOCK_NS


@tagged('post_install', '-at_install')
class TestAbandonCloseLockOrdering(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'B06 Lock Domain',
            'subdomain': 'b06lock',
        })
        # Three agents with strictly ascending ids (creation order).
        cls.agents = cls.env['connect.agent']
        for i in range(3):
            user = cls.env['connect.user'].create({
                'user': new_test_user(cls.env, login='agent_' + ('b06lockagent%s' % i)).id,
                'username': 'b06lockagent%s' % i,
                'domain': cls.domain.id,
                'sip_enabled': False,
                'client_enabled': True,
            })
            cls.agents |= cls.env['connect.agent'].create({
                'connect_user_id': user.id,
            })
        cls.queue = cls.env['connect.queue'].create({
            'name': 'B06 Lock Queue',
        })

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @contextmanager
    def _record_advisory_locks(self, recorded):
        """Spy on Cursor.execute, appending (ns, key) for every
        pg_advisory_xact_lock the driven code issues."""
        orig_execute = Cursor.execute

        def spy(cursor, query, params=None, log_exceptions=True):
            text = query if isinstance(query, str) else str(query)
            if 'pg_advisory_xact_lock' in text and params:
                recorded.append((params[0], params[1]))
            return orig_execute(
                cursor, query, params, log_exceptions=log_exceptions)

        with patch.object(Cursor, 'execute', spy):
            yield

    @staticmethod
    def _first_acquisitions(recorded):
        """Reduce a raw (ns, key) sequence to first acquisitions, mapped
        to the module ordering key (ns_rank, key). Same-transaction
        re-acquisitions are dedup'd: Postgres grants them immediately, so
        only the first take of each (ns, key) participates in deadlock
        ordering."""
        seen = set()
        out = []
        for ns, key in recorded:
            if (ns, key) in seen:
                continue
            seen.add((ns, key))
            out.append((0 if ns == TASK_LOCK_NS else 1, key))
        return out

    def _task(self, caller_sid, state='offered'):
        # state='offered' (not 'pending') so create() skips the immediate
        # push-dispatch — these tests drive the lock paths directly.
        return self.env['connect.task'].create({
            'queue_id': self.queue.id,
            'caller_sid': caller_sid,
            'state': state,
        })

    def _reserve(self, task, agent, offered_at):
        return self.env['connect.task.reservation'].create({
            'task_id': task.id,
            'agent_id': agent.id,
            'offered_at': offered_at,
            'timeout_at': offered_at + timedelta(seconds=30),
        })

    # ------------------------------------------------------------------
    # Tests
    # ------------------------------------------------------------------

    def test_abandon_takes_agent_locks_in_ascending_order(self):
        """Path A: _abandon_while_holding on a task with three open
        reservations must take TASK_LOCK_NS first, then the three LOCK_NS
        keys in ascending agent_id order — regardless of reservation_ids
        iteration order (offered_at DESC, i.e. newest offer first)."""
        task = self._task('CA_B06_ABANDON')
        now = fields.Datetime.now()
        # Newest offer belongs to the HIGHEST agent id, so the raw
        # one2many order (offered_at desc) yields agents in DESCENDING id
        # order — the order a naive iteration would lock in.
        for i, agent in enumerate(self.agents):
            self._reserve(task, agent, now - timedelta(minutes=2 - i))
        # Drop the one2many cache (populated in CREATION order by the
        # inverse-field update) so reservation_ids is re-read from the DB
        # in the model's real 'offered_at desc' order — newest offer /
        # highest agent id first, the order production iterates in.
        task.invalidate_recordset(['reservation_ids'])

        recorded = []
        with self._record_advisory_locks(recorded):
            self.assertTrue(task._abandon_while_holding(reason='b06_test'))

        firsts = self._first_acquisitions(recorded)
        self.assertEqual(
            firsts, sorted(firsts),
            'abandon path acquired advisory locks out of global order '
            '(TASK_LOCK_NS before LOCK_NS, LOCK_NS ascending): %s' % firsts)
        agent_keys = [key for rank, key in firsts if rank == 1]
        self.assertEqual(
            agent_keys, sorted(self.agents.ids),
            'agent advisory locks not taken in ascending agent_id order')
        # Sanity: the task lock was taken, and before any agent lock.
        self.assertEqual(firsts[0], (0, task.id))
        self.assertEqual(task.state, 'abandoned')
        self.assertFalse(task.reservation_ids.filtered(
            lambda r: r.state != 'closed'))

    def test_close_takes_task_lock_before_agent_lock(self):
        """Path B: reservation._close must acquire TASK_LOCK_NS for its
        task BEFORE LOCK_NS for its agent. Pre-C4, _close took only the
        agent lock and then wrote the connect_task row — the exact
        inversion that deadlocked against the abandon path (F-04)."""
        task = self._task('CA_B06_CLOSE')
        agent = self.agents[0]
        now = fields.Datetime.now()
        res = self._reserve(task, agent, now)

        recorded = []
        with self._record_advisory_locks(recorded):
            self.assertTrue(res._close('timed_out'))

        task_locks = [
            i for i, (ns, key) in enumerate(recorded)
            if ns == TASK_LOCK_NS and key == task.id]
        agent_locks = [
            i for i, (ns, key) in enumerate(recorded)
            if ns == LOCK_NS and key == agent.id]
        self.assertTrue(
            task_locks,
            '_close never acquired TASK_LOCK_NS for its task — it writes '
            'the shared connect_task row and must hold the task lock first '
            '(module rule, models/agent.py)')
        self.assertTrue(agent_locks)
        self.assertLess(
            task_locks[0], agent_locks[0],
            '_close acquired the agent lock before the task lock')
        firsts = self._first_acquisitions(recorded)
        self.assertEqual(
            firsts, sorted(firsts),
            'close path acquired advisory locks out of global order: '
            '%s' % firsts)
        self.assertEqual(res.state, 'closed')
        self.assertEqual(res.outcome, 'timed_out')
