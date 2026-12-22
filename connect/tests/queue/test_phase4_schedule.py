# -*- coding: utf-8 -*-
"""Schedule and queue is_open() tests."""

from psycopg2 import IntegrityError

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger


@tagged('post_install', '-at_install')
class TestPhase4Schedule(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({'name': 'P4 Sched Q'})

    def test_no_schedule_means_always_open(self):
        self.assertTrue(self.queue.is_open())

    def test_xor_constraint_neither(self):
        # The exactly-one-target invariant is a DB CHECK, so the INSERT
        # is refused before Python constraints run: the create surfaces
        # an IntegrityError, not a ValidationError. The savepoint keeps
        # the transaction usable for teardown.
        with self.assertRaises(IntegrityError), mute_logger('odoo.sql_db'):
            with self.env.cr.savepoint():
                self.env['connect.queue.schedule'].create({
                    'name': 'bad-neither',
                })

    def test_xor_constraint_both(self):
        agent = self.env['connect.agent'].search([], limit=1)
        if not agent:
            self.skipTest('No agents available')
        with self.assertRaises(IntegrityError), mute_logger('odoo.sql_db'):
            with self.env.cr.savepoint():
                self.env['connect.queue.schedule'].create({
                    'name': 'bad-both',
                    'queue_id': self.queue.id,
                    'agent_id': agent.id,
                })

    def test_queue_only_schedule_ok(self):
        # Queue-only is valid; should not raise.
        sched = self.env['connect.queue.schedule'].create({
            'name': 'queue-only',
            'queue_id': self.queue.id,
        })
        self.assertTrue(sched.id)

    def test_period_start_eq_end_invalid(self):
        """start_time > end_time expresses an overnight (midnight-crossing)
        period, so the only invalid configuration is start == end (zero-length)."""
        sched = self.env['connect.queue.schedule'].create({
            'name': 'sched-zero', 'queue_id': self.queue.id})
        with self.assertRaises(ValidationError):
            self.env['connect.queue.schedule.period'].create({
                'schedule_id': sched.id,
                'day_of_week': '0',
                'start_time': 9.0,
                'end_time': 9.0,
            })

    def test_period_overnight_allowed(self):
        """Overnight periods (22:00-02:00) may be expressed by
        setting start_time > end_time."""
        sched = self.env['connect.queue.schedule'].create({
            'name': 'sched-overnight', 'queue_id': self.queue.id})
        period = self.env['connect.queue.schedule.period'].create({
            'schedule_id': sched.id,
            'day_of_week': '0',
            'start_time': 22.0,
            'end_time': 2.0,
        })
        self.assertTrue(period.id)

    def test_is_open_with_active_period(self):
        sched = self.env['connect.queue.schedule'].create({
            'name': 'sched1', 'queue_id': self.queue.id})
        now = fields.Datetime.now()
        # Period covering the current hour ±1 hour.
        cur = now.hour
        start = max(0.0, cur - 1.0)
        end = min(24.0, cur + 1.0)
        if end <= start:
            end = start + 0.1
        self.env['connect.queue.schedule.period'].create({
            'schedule_id': sched.id,
            'day_of_week': str(now.weekday()),
            'start_time': start,
            'end_time': end,
        })
        self.assertTrue(self.queue.is_open(now))

    def test_is_closed_outside_period(self):
        sched = self.env['connect.queue.schedule'].create({
            'name': 'sched-closed', 'queue_id': self.queue.id})
        # Period that does NOT cover now: opposite weekday.
        now = fields.Datetime.now()
        opposite_day = str((now.weekday() + 3) % 7)
        self.env['connect.queue.schedule.period'].create({
            'schedule_id': sched.id,
            'day_of_week': opposite_day,
            'start_time': 0.0,
            'end_time': 1.0,  # narrow
        })
        self.assertFalse(self.queue.is_open(now))
