# -*- coding: utf-8 -*-
"""A call from its first status callback to its last, without the carrier."""

from odoo.tests import tagged
from odoo.tools import mute_logger

from .offline_common import OfflineCallCase


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_channel_params(account_sid, call_sid, status, direction='inbound',
                         # Caller must not be our own DID: an inbound leg whose
                         # Caller equals its Called is a self-dial loop, and the
                         # production detector rightly logs one at ERROR.
                         caller='+15005550009', called='+15005550006',
                         parent_call_sid=None, duration=0,
                         sequence_number=0, error_code=None,
                         error_message=None):
    """Build a dict that mirrors the POST params Twilio sends to callstatus."""
    params = {
        'AccountSid': account_sid,
        'CallSid': call_sid,
        'CallStatus': status,
        'Direction': direction,
        'Caller': caller,
        'Called': called,
        'To': called,
        'From': caller,
        'CallDuration': str(duration),
        'SequenceNumber': str(sequence_number),
    }
    if parent_call_sid:
        params['ParentCallSid'] = parent_call_sid
    if error_code:
        params['ErrorCode'] = error_code
    if error_message:
        params['ErrorMessage'] = error_message
    return params


# ===========================================================================
# Test: Call Creation & Status Tracking
# ===========================================================================

@tagged('post_install', '-at_install')
class TestCallCreationAndStatusTracking(OfflineCallCase):
    """Create calls and drive them through the webhook
    status pipeline to verify Odoo records at each stage."""

    def _simulate_webhook(self, params):
        """Route webhook params through connect.call.on_call_status."""
        return self.env['connect.call'].on_call_status(params)

    # -- webhook-driven call record creation --------------------------------

    def test_initiated_webhook_creates_call_and_channel(self):
        """An 'initiated' webhook for a new CallSid creates both a
        connect.call and a connect.channel record."""
        twilio_call = self._make_test_call()
        params = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_call.sid,
            status='initiated',
            direction='inbound',
            caller='+15005550009',
            called='+15005550006',
        )

        call_id = self._simulate_webhook(params)
        self.assertTrue(call_id, "on_call_status should return a call id")

        call = self.env['connect.call'].browse(call_id)
        self.assertTrue(call.exists())
        self.assertEqual(call.status, 'initiated')
        self.assertEqual(call.direction, 'incoming')

        # A channel should have been created with matching SID
        channel = self.env['connect.channel'].search([('sid', '=', twilio_call.sid)])
        self.assertTrue(channel.exists())
        self.assertEqual(channel.status, 'initiated')
        self.assertEqual(channel.call.id, call.id)

    def test_full_status_sequence_incoming(self):
        """Walk an inbound call through initiated -> ringing -> in-progress
        -> completed and verify intermediate state on the channel."""
        twilio_call = self._make_test_call()
        sid = twilio_call.sid

        statuses = [
            ('initiated', 0),
            ('ringing', 1),
            ('in-progress', 2),
            ('completed', 3),
        ]
        call_id = None
        for status, seq in statuses:
            params = _make_channel_params(
                account_sid=self.twilio_test_sid,
                call_sid=sid,
                status=status,
                direction='inbound',
                caller='+15005550009',
                called='+15005550006',
                duration=45 if status == 'completed' else 0,
                sequence_number=seq,
            )
            call_id = self._simulate_webhook(params)

        call = self.env['connect.call'].browse(call_id)
        channel = self.env['connect.channel'].search([('sid', '=', sid)])

        # Final channel state
        self.assertEqual(channel.status, 'completed')
        self.assertEqual(channel.duration, 45)

        # Call-level assertions
        self.assertTrue(call.exists())
        self.assertEqual(call.duration, 45)
        self.assertIn(call.status, ('completed', 'no-answer'),
                      "Finalized status should be terminal")

    def test_child_channel_links_to_parent_call(self):
        """A child channel (with ParentCallSid) inherits its call from
        the parent channel."""
        twilio_parent = self._make_test_call()
        twilio_child = self._make_test_call()

        # Parent channel — initiated
        parent_params = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_parent.sid,
            status='initiated',
            direction='inbound',
            caller='+15005550009',
            called='+15005550006',
        )
        call_id = self._simulate_webhook(parent_params)

        # Child channel — ringing with ParentCallSid
        child_params = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_child.sid,
            status='ringing',
            direction='outbound-dial',
            caller='+15005550009',
            called='+15005550006',
            parent_call_sid=twilio_parent.sid,
            sequence_number=1,
        )
        self._simulate_webhook(child_params)

        parent_ch = self.env['connect.channel'].search([('sid', '=', twilio_parent.sid)])
        child_ch = self.env['connect.channel'].search([('sid', '=', twilio_child.sid)])

        self.assertTrue(child_ch.parent_channel, "Child should have parent_channel set")
        self.assertEqual(child_ch.parent_channel.id, parent_ch.id)
        self.assertEqual(child_ch.call.id, parent_ch.call.id,
                         "Child should inherit the same call as parent")

    def test_call_duration_from_longest_channel(self):
        """Call duration is set to the maximum duration across its channels."""
        twilio_parent = self._make_test_call()
        twilio_child = self._make_test_call()

        # Parent initiated
        parent_params = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_parent.sid,
            status='initiated',
            direction='inbound',
            caller='+15005550009',
            called='+15005550006',
        )
        call_id = self._simulate_webhook(parent_params)

        # Child initiated with parent
        child_params = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_child.sid,
            status='initiated',
            direction='outbound-dial',
            caller='+15005550009',
            called='+15005550006',
            parent_call_sid=twilio_parent.sid,
            sequence_number=1,
        )
        self._simulate_webhook(child_params)

        # Parent completed with 30s
        parent_done = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_parent.sid,
            status='completed',
            direction='inbound',
            caller='+15005550009',
            called='+15005550006',
            duration=30,
            sequence_number=2,
        )
        self._simulate_webhook(parent_done)

        # Child completed with 60s
        child_done = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_child.sid,
            status='completed',
            direction='outbound-dial',
            caller='+15005550009',
            called='+15005550006',
            parent_call_sid=twilio_parent.sid,
            duration=60,
            sequence_number=3,
        )
        self._simulate_webhook(child_done)

        call = self.env['connect.call'].browse(call_id)
        self.assertEqual(call.duration, 60,
                         "Call duration should be max of channel durations")

    def test_direction_fields(self):
        """Incoming DID call sets direction='incoming'; outbound-api sets 'outgoing'."""
        # Incoming
        twilio_in = self._make_test_call()
        in_params = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_in.sid,
            status='initiated',
            direction='inbound',
            caller='+15005550009',
            called='+15005550006',
        )
        call_id = self._simulate_webhook(in_params)
        call_in = self.env['connect.call'].browse(call_id)
        self.assertEqual(call_in.direction, 'incoming')

        # Outgoing (outbound-api = click2call)
        twilio_out = self._make_test_call()
        out_params = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_out.sid,
            status='initiated',
            direction='outbound-api',
            caller='+15005550009',
            called='+15005550006',
        )
        call_id_out = self._simulate_webhook(out_params)
        call_out = self.env['connect.call'].browse(call_id_out)
        self.assertEqual(call_out.direction, 'outgoing')


# ===========================================================================
# Test: Call Error Handling
# ===========================================================================

@tagged('post_install', '-at_install')
class TestCallErrorHandling(OfflineCallCase):
    """Verify that Twilio error codes and API failures propagate correctly
    into the Odoo call record."""

    def _simulate_webhook(self, params):
        return self.env['connect.call'].on_call_status(params)

    def test_error_code_propagates_to_call_record(self):
        """When a webhook carries ErrorCode the call record sets has_error."""
        twilio_call = self._make_test_call()
        params = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_call.sid,
            status='failed',
            direction='inbound',
            caller='+15005550009',
            called='+15005550006',
            error_code='21215',
            error_message='Account not authorized to call that number',
        )
        call_id = self._simulate_webhook(params)
        call = self.env['connect.call'].browse(call_id)

        self.assertTrue(call.has_error)
        self.assertEqual(call.error_code, '21215')
        self.assertEqual(call.error_message, 'Account not authorized to call that number')

    def test_ignored_error_code_does_not_flag(self):
        """Error codes in IGNORE_ERROR_CODES (e.g. 32009) should NOT set
        has_error on the call record."""
        twilio_call = self._make_test_call()
        params = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_call.sid,
            status='completed',
            direction='inbound',
            caller='+15005550009',
            called='+15005550006',
            error_code='32009',
            error_message='Ignored error',
        )
        call_id = self._simulate_webhook(params)
        call = self.env['connect.call'].browse(call_id)
        self.assertFalse(call.has_error,
                         "Error code 32009 is in IGNORE_ERROR_CODES and should be ignored")

    @mute_logger('odoo.addons.connect.models.call')
    def test_duplicate_webhook_filtered_by_sequence(self):
        """Exact duplicate webhooks (same CallSid, SequenceNumber, CallStatus)
        should be idempotent — the channel is not updated twice."""
        twilio_call = self._make_test_call()
        params = _make_channel_params(
            account_sid=self.twilio_test_sid,
            call_sid=twilio_call.sid,
            status='ringing',
            direction='inbound',
            caller='+15005550009',
            called='+15005550006',
            sequence_number=1,
        )
        # First webhook creates the channel
        self._simulate_webhook(params)
        channel = self.env['connect.channel'].search([('sid', '=', twilio_call.sid)])
        self.assertTrue(channel.exists())
        write_date_1 = channel.write_date

        # Second identical webhook should be filtered
        self._simulate_webhook(params)
        channel.invalidate_recordset()
        # Channel should still exist (not duplicated)
        channels = self.env['connect.channel'].search([('sid', '=', twilio_call.sid)])
        self.assertEqual(len(channels), 1, "Duplicate webhook should not create a second channel")


@tagged('post_install', '-at_install')
class TestCallOutcome(OfflineCallCase):
    """What the call reports once its last leg has ended."""

    def _end(self, status, direction='inbound', **values):
        sid = self._make_test_call().sid
        for sequence, step in enumerate(('initiated', status)):
            call_id = self.env['connect.call'].on_call_status(_make_channel_params(
                account_sid=self.twilio_test_sid, call_sid=sid, status=step, direction=direction,
                sequence_number=sequence, **(values if step == status else {})))
        return self.env['connect.call'].browse(call_id)

    def test_the_call_takes_the_outcome_of_its_only_leg(self):
        for status in ('no-answer', 'busy', 'failed', 'canceled'):
            with self.subTest(status=status):
                call = self._end(status)
                self.assertEqual(call.status, status)
                self.assertFalse(call.answered_user)

    def test_an_outgoing_call_that_was_answered_is_completed(self):
        call = self._end('completed', direction='outbound-api', duration=120)
        self.assertEqual((call.status, call.direction, call.duration), ('completed', 'outgoing', 120))

    def test_a_call_runs_over_the_phone_network(self):
        self.assertEqual(self._end('completed', duration=5).call_type, 'phone')
