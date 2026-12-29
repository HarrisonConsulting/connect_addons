# -*- coding: utf-8 -*-
"""A-01 / A-04 / A-05 — the callback chain, end to end.

A-01: the entry-to-task migration carried PIN REDEMPTION over to
connect.task but never the minting: live code stamped callback_sent_at
only, callback_pin_expires_at stayed NULL, and the redemption domain's
('callback_pin_expires_at', '>', now) matched nothing — every fresh PIN
read as expired. connect.task._mint_callback_pin is the writer.

A-04: even with a valid PIN, redemption used to clear nothing: the task
kept the hunt-exhausted stamp (dispatch refuses), the terminal state
(dispatch refuses), the spent attempt counters, and the DEAD original
caller_sid (_hunt_exhausted_reason stamps caller_gone) — so the rejoined
caller held in an empty conference forever. verify_pin_and_rejoin now
resets all of it and repoints the leg-of-record to the redeemer leg.

A-05: the `callback` overflow action promised a callback nothing would
make (no PIN, no expiry, dead cron). It now routes through the same
mint+deliver path as the caller-initiated offer.
"""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestCallbackChain(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['ir.config_parameter'].set_param(
            'connect.api_url', 'https://api.example.com/')
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Callback Domain', 'subdomain': 'callback',
        })
        cls.queue = cls.env['connect.queue'].create({
            'name': 'Callback Q',
            'strategy': 'longest_idle',
            'max_wait_time': 300,
            'max_dial_attempts': 3,
        })
        cls.Task = cls.env['connect.task'].sudo()
        cls.Dispatcher = cls.env['connect.dispatcher']
        cls.tool = cls.env['connect.tool'].create({'name': 'Callback line', 'adapter': 'twilio'})
        cls.ready = cls.env.ref('connect.activity_ready')

    def _task(self, caller_sid, **extra):
        """A pending task with nothing dialing yet — post-create dispatch
        stubbed out, tests drive dispatch explicitly."""
        with patch.object(type(self.Dispatcher), 'dispatch_task',
                          return_value=False):
            return self.Task.create({
                'queue_id': self.queue.id,
                'tool_id': self.tool.id,
                'caller_sid': caller_sid,
                'caller_number': '+15550100',
                'state': 'pending',
                **extra,
            })

    def _ready_agent(self, username):
        user = self.env['connect.user'].with_context(
            no_twilio_create=True).create({
                'user': new_test_user(self.env, login=username).id,
                'username': username, 'domain': self.domain.id,
                'sip_enabled': False, 'client_enabled': True,
            })
        agent = self.env['connect.agent'].create({'connect_user_id': user.id})
        self.env['connect.agent.queue'].create({
            'agent_id': agent.id, 'queue_id': self.queue.id,
        })
        agent.set_activity(self.ready.id)
        return agent

    # ------------------------------------------------------------------
    # Minting
    # ------------------------------------------------------------------
    def test_mint_stamps_pin_and_expiry(self):
        """The A-01 regression: expiry must be written, and must honor
        callback_sent_at + queue.callback_pin_ttl_minutes."""
        task = self._task('CAcb_mint')
        task._mint_callback_pin('+15550100')
        self.assertTrue(task.callback_pin)
        self.assertEqual(len(task.callback_pin), 6)
        self.assertTrue(task.callback_pin.isdigit())
        self.assertTrue(task.callback_requested)
        self.assertEqual(task.callback_number, '+15550100')
        self.assertTrue(task.callback_sent_at)
        self.assertEqual(
            task.callback_pin_expires_at,
            task.callback_sent_at + timedelta(
                minutes=self.queue.callback_pin_ttl_minutes or 60),
            'expiry is callback_sent_at + queue TTL (field-help contract)')

    def test_remint_keeps_live_pin_refreshes_ttl(self):
        """A re-request while an unredeemed PIN is live must not rotate the
        PIN the caller may already hold — only refresh the TTL."""
        task = self._task('CAcb_remint')
        task._mint_callback_pin('+15550100')
        pin = task.callback_pin
        task.sudo().write({'callback_pin_expires_at': (
            fields.Datetime.now() + timedelta(minutes=1))})
        task._mint_callback_pin('+15550100')
        self.assertEqual(task.callback_pin, pin)
        self.assertGreater(
            task.callback_pin_expires_at,
            fields.Datetime.now() + timedelta(minutes=30))

    def test_collision_with_live_pin_regenerates(self):
        """A PIN duplicated across two unredeemed tasks would let one number
        redeem the other's task — regenerate on collision."""
        other = self._task('CAcb_clash_holder')
        other.sudo().write({'callback_pin': '111111'})
        task = self._task('CAcb_clash')
        with patch(
                'odoo.addons.connect.models.queue.task.secrets.randbelow',
                side_effect=[111111, 222222]):
            pin = task._generate_callback_pin()
        self.assertEqual(pin, '222222')

    # ------------------------------------------------------------------
    # Redemption outcomes
    # ------------------------------------------------------------------
    def test_minted_pin_verifies_before_expiry(self):
        task = self._task('CAcb_valid')
        task._mint_callback_pin('+15550100')
        result = self.Task.verify_pin_and_rejoin(
            task.callback_pin, '+15550100', call_sid='CAcb_valid_redeem')
        self.assertEqual(result, task)
        self.assertTrue(task.is_bridge)
        self.assertTrue(task.callback_pin_redeemed_at)

    def test_pin_fails_after_expiry(self):
        task = self._task('CAcb_expired')
        task._mint_callback_pin('+15550100')
        task.sudo().write({'callback_pin_expires_at': (
            fields.Datetime.now() - timedelta(seconds=1))})
        result = self.Task.verify_pin_and_rejoin(
            task.callback_pin, '+15550100')
        self.assertEqual(result, 'expired')
        self.assertFalse(task.callback_pin_redeemed_at)

    def test_pin_fails_when_already_redeemed(self):
        task = self._task('CAcb_reuse')
        task._mint_callback_pin('+15550100')
        pin = task.callback_pin
        self.assertEqual(
            self.Task.verify_pin_and_rejoin(pin, '+15550100'), task)
        self.assertEqual(
            self.Task.verify_pin_and_rejoin(pin, '+15550100'), 'expired',
            'a redeemed PIN is one-shot')

    def test_unknown_pin_is_invalid(self):
        task = self._task('CAcb_unknown')
        task._mint_callback_pin('+15550100')
        wrong = '000000' if task.callback_pin != '000000' else '000001'
        self.assertFalse(
            self.Task.verify_pin_and_rejoin(wrong, '+15559999'))

    # ------------------------------------------------------------------
    # The redeemed task must be dispatchable
    # ------------------------------------------------------------------
    def _wrecked_callback_task(self, caller_sid):
        """A task the way the callback overflow leaves it: PIN minted, then
        hunt-exhausted bookkeeping, a terminal state, spent counters, and a
        DEAD original caller leg."""
        task = self._task(caller_sid)
        task._mint_callback_pin('+15550100')
        now = fields.Datetime.now()
        task.sudo().write({
            'state': 'timed_out',
            'ended_at': now,
            'hunt_exhausted_at': now,
            'hunt_exhausted_reason': 'endpoints_unreachable',
            'dial_attempts': 5,
            'unreachable_attempts': 3,
            'unreachable_since': now - timedelta(seconds=120),
            'candidates_empty_since': now - timedelta(seconds=120),
        })
        self.env['connect.channel'].create({
            'sid': caller_sid, 'status': 'completed',
        })
        return task

    def test_rejoin_resets_hunt_state_and_repoints_caller(self):
        task = self._wrecked_callback_task('CAcb_dead_leg')
        # The trap without the reset: spent counters and the dead original
        # leg each stop the very first dispatch on their own.
        self.assertTrue(task._hunt_exhausted_reason())
        result = self.Task.verify_pin_and_rejoin(
            task.callback_pin, '+15550100', call_sid='CAcb_new_leg')
        self.assertEqual(result, task)
        self.assertEqual(task.state, 'pending')
        self.assertFalse(task.ended_at)
        self.assertFalse(task.hunt_exhausted_at)
        self.assertFalse(task.hunt_exhausted_reason)
        self.assertEqual(task.dial_attempts, 0)
        self.assertEqual(task.unreachable_attempts, 0)
        self.assertFalse(task.unreachable_since)
        self.assertFalse(task.candidates_empty_since)
        self.assertFalse(task.callback_requested,
                         'left True, a rejoined hangup is never abandoned')
        self.assertEqual(task.caller_sid, 'CAcb_new_leg')
        self.assertEqual(task.redeemer_call_sid, 'CAcb_new_leg')
        self.assertFalse(task._hunt_exhausted_reason(),
                         'no stop may survive the rejoin')

    def test_redeemed_pin_produces_dispatchable_task(self):
        """End to end: redeem, dispatch, and an agent is actually offered
        the bridge task."""
        self._ready_agent('cbagenta')
        task = self._wrecked_callback_task('CAcb_dispatch')
        self.Task.verify_pin_and_rejoin(
            task.callback_pin, '+15550100', call_sid='CAcb_dispatch_new')
        # The Twilio dial itself is deferred to a queue_job
        # (_offer_reservation), so the offered reservation IS the
        # observable dispatch outcome here; patch the inline fallback so a
        # runnerless test env never reaches Twilio.
        with patch.object(type(self.Dispatcher), '_dial_agent_for_bridge',
                          return_value=True):
            self.assertTrue(self.Dispatcher.dispatch_task(task))
        offered = task.reservation_ids.filtered(
            lambda r: r.state == 'offered')
        self.assertTrue(offered, 'the rejoined caller gets a real offer')

    def test_max_duration_clocks_the_new_hold_not_the_original(self):
        """entered_at is immutable and may already be past max_wait_time at
        redemption; the ceiling must clock the NEW hold or the redeemed task
        is stopped before a single dial."""
        old = fields.Datetime.now() - timedelta(
            seconds=self.queue.max_wait_time + 60)
        task = self._task('CAcb_oldentry', entered_at=old)
        task._mint_callback_pin('+15550100')
        self.assertEqual(task._hunt_exhausted_reason(), 'max_duration')
        self.Task.verify_pin_and_rejoin(
            task.callback_pin, '+15550100', call_sid='CAcb_oldentry_new')
        self.assertFalse(task._hunt_exhausted_reason())

    # ------------------------------------------------------------------
    # The callback overflow action mints a redeemable PIN
    # ------------------------------------------------------------------
    def test_overflow_callback_mints_redeemable_pin(self):
        self.queue.overflow_action = 'callback'
        task = self._task('CAcb_overflow')
        with patch.object(type(self.Task), '_deliver_callback_pin',
                          return_value=None) as deliver, \
                patch.object(type(self.queue), '_push_twiml_to_call',
                             return_value=True) as push:
            task._overflow()
        deliver.assert_called_once()
        twiml = push.call_args.args[1]
        self.assertTrue(task.callback_pin)
        self.assertTrue(task.callback_pin_expires_at)
        self.assertTrue(task.callback_requested)
        self.assertEqual(task.callback_number, '+15550100')
        self.assertIn('Hangup', twiml)
        # The promise is now real: the minted PIN redeems.
        result = self.Task.verify_pin_and_rejoin(
            task.callback_pin, '+15550100', call_sid='CAcb_overflow_new')
        self.assertEqual(result, task)
        self.assertEqual(task.state, 'pending')

    # ------------------------------------------------------------------
    # The voicemail overflow action wires recording ingestion
    # ------------------------------------------------------------------
    def test_overflow_voicemail_wires_recording_callback(self):
        self.queue.overflow_action = 'voicemail'
        task = self._task('CAcb_vm')
        with patch.object(type(self.queue), '_push_twiml_to_call',
                          return_value=True) as push:
            task._overflow()
        twiml = push.call_args.args[1]
        self.assertIn('recordingStatusCallback=', twiml)
        self.assertIn('twilio/webhook/vm_recordingstatus', twiml,
                      'recordings must reach the CE ingestion route')
        self.assertEqual(task.state, 'timed_out')
