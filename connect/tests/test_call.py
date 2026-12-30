# -*- coding: utf-8 -*-
"""Tests for connect.call model."""

from datetime import datetime, timedelta

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import tagged
from .common import ConnectTestCase, ConnectTestCommon


@tagged('post_install', '-at_install')
class TestCall(ConnectTestCase):
    """Test connect.call model functionality."""

    def test_call_create_basic(self):
        """Test basic call creation."""
        call = self._create_test_call(
            direction='incoming',
            status='completed',
            caller='+15551234567',
            called='+15559876543',
        )
        self.assertTrue(call.id)
        self.assertEqual(call.direction, 'incoming')
        self.assertEqual(call.status, 'completed')
        self.assertEqual(call.caller, '+15551234567')
        self.assertEqual(call.called, '+15559876543')

    def test_call_duration_human_format(self):
        """Test duration_human computed field."""
        call = self._create_test_call()
        call.duration = 125  # 2 minutes 5 seconds
        self.assertEqual(call.duration_human, '02:05')

    def test_call_duration_zero(self):
        """Test duration_human when duration is 0."""
        call = self._create_test_call()
        call.duration = 0
        self.assertEqual(call.duration_human, '00:00')

    def test_call_duration_minutes(self):
        """Test duration_minutes computed field."""
        call = self._create_test_call()
        call.duration = 125
        self.assertAlmostEqual(call.duration_minutes, 2.08, places=2)

    def test_call_with_partner(self):
        """Test call creation with partner."""
        call = self._create_test_call(partner=self.partner_1.id)
        self.assertEqual(call.partner.id, self.partner_1.id)

    def test_call_directions(self):
        """Test incoming and outgoing call directions."""
        incoming = self._create_test_call(direction='incoming')
        outgoing = self._create_test_call(direction='outgoing')

        self.assertEqual(incoming.direction, 'incoming')
        self.assertEqual(outgoing.direction, 'outgoing')


@tagged('post_install', '-at_install')
class TestCallChannel(ConnectTestCase):
    """Test call with channel relationship."""

    def test_call_with_channel(self):
        """Test call creation with associated channel."""
        call = self._create_test_call(create_channel=True)
        self.assertTrue(call.channels)
        self.assertEqual(len(call.channels), 1)
        self.assertEqual(call.channels[0].call.id, call.id)


@tagged('post_install', '-at_install')
class TestStaleCalls(ConnectTestCase):
    """The cron ends calls whose last event never came."""

    def test_cron_reconciles_stale_ringing(self):
        """Ringing rows older than the early threshold become failed."""
        call = self._create_test_call(status='ringing')
        old = fields.Datetime.now() - timedelta(hours=2)
        self.env.cr.execute(
            "UPDATE connect_call SET write_date = %s, create_date = %s WHERE id = %s",
            [old, old, call.id],
        )
        n = self.env['connect.call']._cron_reconcile_stale_calls()
        call.invalidate_recordset()
        self.assertGreaterEqual(n, 1)
        self.assertEqual(call.status, 'failed')
        self.assertEqual(call.error_code, 'stale_no_terminal')

    def test_cron_leaves_fresh_in_progress(self):
        """A live in-progress call is not aged out."""
        call = self._create_test_call(status='in-progress')
        self.env['connect.call']._cron_reconcile_stale_calls()
        call.invalidate_recordset()
        self.assertEqual(call.status, 'in-progress')


@tagged('post_install', '-at_install')
class TestCallStartTime(ConnectTestCommon):
    """A call keeps the time its first leg started, apart from when Odoo logged it."""

    def test_new_call_starts_when_logged(self):
        call = self._create_call()
        self.assertEqual(call.started_at, call.create_date)

    def test_event_time_is_first_leg_only(self):
        first = datetime(2025, 1, 25, 23, 59, 57)
        later = datetime(2025, 1, 26, 0, 0, 1)
        channel = self._create_channel('delayed-first')
        child = self._create_channel('delayed-second', parent_channel=channel.id)
        calls = self.env['connect.call']
        calls.process_call_event(channel, started_at=first)
        calls.process_call_event(child, started_at=later)
        calls.process_call_event(channel, started_at=later)
        self.assertEqual(channel.call, child.call)
        self.assertEqual(channel.call.started_at, first)
        self.assertNotEqual(channel.call.create_date, first)
        self.assertIn('2025-01-26 00:59:57', channel.call.with_context(tz='Europe/Warsaw').name)
        with self.assertRaises(AccessError):
            channel.call.with_user(self.basic_user).write({'started_at': later})

    def test_delayed_call_order_preserves_audit_time(self):
        recent = self._create_call(started_at='2025-01-26 00:00:01')
        late = self._create_call(started_at='2025-01-25 23:59:57')
        result = recent.get_widget_calls([('id', 'in', (recent | late).ids)])
        self.assertEqual([r['id'] for r in result], [recent.id, late.id])
        self.assertIn('create_date', result[0])
        self.assertIn('started_at', result[0])
        self.assertNotEqual(result[0]['create_date'], result[0]['started_at'])
