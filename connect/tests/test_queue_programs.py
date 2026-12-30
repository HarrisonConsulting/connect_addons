# -*- coding: utf-8 -*-
"""The programs the queue builds once for every carrier: the hold, the
overflow treatments, the callback offer and its answer."""

import logging
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, tagged

from odoo.addons.connect.models.queue.queue import QUEUE_PROMPTS
from odoo.addons.connect.tools import carrier as neutral

MUSIC = 'https://hold.example/music.mp3'


@tagged('post_install', '-at_install')
class TestQueuePrograms(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['ir.config_parameter'].sudo().set_param(
            'connect.default_hold_music_url', MUSIC)
        cls.queue = cls.env['connect.queue'].create({
            'name': 'Programs Q', 'task_channel': 'voice'})
        cls.Task = cls.env['connect.task'].sudo()

    def _task(self, sid, **extra):
        with patch.object(type(self.env['connect.dispatcher']),
                          'dispatch_task', return_value=False):
            return self.Task.create({
                'queue_id': self.queue.id,
                'caller_sid': sid,
                'caller_number': '+15550100',
                'state': 'pending',
                **extra,
            })

    def _prompt(self, field_name, kind, seed, task):
        return self.queue._prompt_verb(field_name, QUEUE_PROMPTS[kind], seed, task)

    # ------------------------------------------------------------------
    # The hold
    # ------------------------------------------------------------------

    def test_hold_first_in_line(self):
        task = self._task('PRG_first', entered_at=fields.Datetime.now())
        self.assertEqual(self.queue._hold_program(task, 'hold'), (
            self.queue._queue_prompt('next_in_line'),
            neutral.Play(MUSIC),
            neutral.Redirect(),
        ))

    def test_hold_third_in_line(self):
        now = fields.Datetime.now()
        self._task('PRG_a', entered_at=now - timedelta(seconds=60))
        self._task('PRG_b', entered_at=now - timedelta(seconds=30))
        task = self._task('PRG_c', entered_at=now)
        program = self.queue._hold_program(task, 'hold')
        self.assertEqual(program, (
            self.queue._queue_prompt('position', {'position': 3, 'task': task}),
            neutral.Play(MUSIC),
            neutral.Redirect(),
        ))
        self.assertNotEqual(program[0], self.queue._queue_prompt('next_in_line'))

    def test_hold_without_music_pauses(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.default_hold_music_url', '')
        task = self._task('PRG_silent', entered_at=fields.Datetime.now())
        # A carrier module may bring music of its own for its calls.
        with patch.object(type(task), '_carrier_provider', return_value='silent_carrier'):
            program = self.queue._hold_program(task, 'hold')
        self.assertEqual(program[-2:], (neutral.Pause(20), neutral.Redirect()))

    def test_hold_bridge(self):
        task = self._task('PRG_bridge', is_bridge=True)
        with patch.object(type(self.queue), '_prompt_audio', return_value=None):
            self.assertEqual(self.queue._hold_program(task, 'hold'),
                             (neutral.Pause(60), neutral.Redirect()))
        self.assertEqual(self.queue._hold_program(task, 'overflow'),
                         (neutral.Pause(5), neutral.Redirect()))

    def test_hold_while_moved_out(self):
        task = self._task('PRG_moving', entered_at=fields.Datetime.now())
        for decision in ('overflow', 'callback_offer'):
            self.assertEqual(self.queue._hold_program(task, decision),
                             (neutral.Pause(5), neutral.Redirect()))

    # ------------------------------------------------------------------
    # Moved out of the room
    # ------------------------------------------------------------------

    def test_overflow_voicemail(self):
        self.queue.overflow_action = 'voicemail'
        task = self._task('PRG_vm')
        self.assertEqual(self.queue._redirect_program(task, 'overflow'), (
            self._prompt('overflow_audio_id', 'overflow_voicemail', None, task),
            neutral.Record(event='voicemail', max_seconds=120),
        ))

    def test_overflow_callback(self):
        self.queue.overflow_action = 'callback'
        task = self._task('PRG_cb')
        self.assertEqual(self.queue._redirect_program(task, 'overflow'), (
            self._prompt('overflow_audio_id', 'overflow_callback', None, task),
            self._prompt('overflow_callback_audio_id', 'callback_pin_saved',
                         'audio_callback_pin_saved', task),
            neutral.Hangup(),
        ))

    def test_overflow_hangup(self):
        self.queue.overflow_action = 'hangup'
        task = self._task('PRG_hangup')
        self.assertEqual(self.queue._redirect_program(task, 'overflow'), (
            self._prompt('overflow_audio_id', 'overflow_hangup', None, task),
            neutral.Hangup(),
        ))

    def test_callback_offer(self):
        task = self._task('PRG_offer')
        self.assertEqual(self.queue._redirect_program(task, 'callback_offer'), (
            neutral.Gather(
                event='callback_choice:%d' % self.queue.id, digits=1, timeout=5,
                prompts=(self._prompt(
                    'callback_offer_audio_id', 'callback_offer', None, task),)),
            neutral.Park(
                room=task.conference_name,
                wait_event='hold:%d' % self.queue.id, end_on_exit=True),
        ))

    def test_callback_choice(self):
        task = self._task('PRG_choice')
        program = self.queue.on_callback_choice('stand-in', task, '9')
        self.assertEqual(program, (neutral.Park(
            room=task.conference_name,
            wait_event='hold:%d' % self.queue.id, end_on_exit=True),))
        self.assertFalse(task.callback_requested)
        with patch.object(type(self.Task), '_deliver_callback_pin') as deliver:
            program = self.queue.on_callback_choice('stand-in', task, '1')
        deliver.assert_called_once_with()
        self.assertTrue(task.callback_requested)
        self.assertEqual(program[-1], neutral.Hangup())

    # ------------------------------------------------------------------
    # What the carrier offers
    # ------------------------------------------------------------------

    def test_callback_offer_needs_originate_callback(self):
        task = self._task('PRG_no_callback', callback_offer_eligible=True)
        Carrier = type(self.env['connect.carrier'])
        calls = []

        def carrier_call(carrier, capability, provider, *args):
            calls.append((capability, provider) + args)
            return args[2] if capability == 'hold_loop' else True

        with patch.object(type(self.queue), '_hold_decision',
                          return_value='callback_offer'), \
                patch.object(Carrier, 'carrier_capabilities',
                             return_value={'originate_callback': False}), \
                patch.object(Carrier, '_carrier_call', carrier_call):
            program = self.queue.on_hold('stand-in', task)
        self.assertEqual([call[0] for call in calls], ['hold_loop'])
        self.assertEqual(calls[0][3], 'hold')
        self.assertEqual(program, self.queue._hold_program(task, 'hold'))
        self.assertFalse(task.callback_offer_eligible)

    def test_a_skipped_offer_is_not_decided_again(self):
        """A carrier that cannot call back spends the offer on the first
        hold request, so the next one holds without deciding it again."""
        task = self._task('PRG_offer_once', callback_offer_eligible=True)
        Carrier = type(self.env['connect.carrier'])
        decisions = []

        def carrier_call(carrier, capability, provider, *args):
            decisions.append(args[1])
            return args[2]

        def prompt_audio(queue, field_name, seed=None):
            # Any record will do: the offer is decided only when one is set.
            return queue if field_name == 'callback_offer_audio_id' else None

        with patch.object(type(self.queue), '_prompt_audio', prompt_audio), \
                patch.object(Carrier, 'carrier_capabilities',
                             return_value={'originate_callback': False}), \
                patch.object(Carrier, '_carrier_call', carrier_call), \
                self.assertLogs('odoo.addons.connect.models.queue.carrier_events',
                                logging.INFO) as logs:
            self.queue.on_hold('stand-in', task)
            self.queue.on_hold('stand-in', task)
        self.assertEqual(decisions, ['hold', 'hold'])
        self.assertFalse(task.callback_offer_eligible)
        for event in ('conference_callback_offer', 'callback_offer_skipped'):
            self.assertEqual(
                sum('event=%s ' % event in line for line in logs.output), 1, event)
