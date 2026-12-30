# -*- coding: utf-8 -*-
"""The Twilio markup each queue and campaign scenario renders, held as goldens.

Each scenario renders on a fixed api_url with fixed call references, swaps the
per-run values (queue id, conference room, PIN) for placeholders, and compares the result
byte for byte with ``golden/<scenario>.xml``. A missing or different golden
fails and logs the rendering between ``GOLDEN <name> BEGIN`` and
``GOLDEN <name> END`` so it can be read back into the file.
"""

import logging
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.tests import TransactionCase, tagged

_logger = logging.getLogger(__name__)

GOLDEN_DIR = os.path.join(os.path.dirname(__file__), 'golden')
API_URL = 'https://parity.example/'
HOLD_MUSIC = 'https://com.twilio.music.classical.s3.amazonaws.com/BusyStrings.mp3'


@tagged('post_install', '-at_install')
class TestQueueParityTwiml(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['ir.config_parameter'].set_param('connect.api_url', API_URL)
        cls.env['ir.config_parameter'].set_param(
            'connect.default_hold_music_url', HOLD_MUSIC)
        cls.env['connect.settings'].sudo().set_param(
            'default_twilio_voice', cls.env.ref('connect_pbx.voice_twilio_polly_matthew_generative').id)
        cls.Audio = cls.env['connect.audio'].sudo()
        cls.queue = cls.env['connect.queue'].create({
            'name': 'Parity Q', 'task_channel': 'voice',
        })
        cls.Task = cls.env['connect.task'].sudo()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True).create({
                'friendly_name': 'Parity Domain', 'subdomain': 'parityq',
            })
        odoo_user = cls.env['res.users'].create({
            'name': 'parityagent', 'login': 'parityagent@example.com'})
        cls.connect_user = cls.env['connect.user'].with_context(
            no_twilio_create=True).create({
                'user': odoo_user.id,
                'username': 'parityagent',
                'domain': cls.domain.id,
                'sip_enabled': True,
                'client_enabled': True,
            })
        cls.agent = cls.env['connect.agent'].create(
            {'connect_user_id': cls.connect_user.id})

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _tts(self, name, text):
        return self.Audio.create({
            'name': name, 'source': 'twilio_tts', 'static_text': text,
            'state': 'reviewed'})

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

    def _normalise(self, markup, task=None):
        markup = str(markup).replace(
            'queue/%d/' % self.queue.id, 'queue/{queue}/')
        if task and task.conference_name:
            markup = markup.replace(task.conference_name, '{conference}')
        if task and task.callback_pin:
            markup = markup.replace(task.callback_pin, '{pin}')
            markup = markup.replace(' '.join(task.callback_pin), '{pin_spoken}')
        return markup

    def _redirect_markup(self, task, purpose):
        """The markup the caller's leg is moved onto for `purpose`."""
        body, _mimetype = self.env['connect.carrier'].carrier_render(
            'twilio', self.queue._redirect_program(task, purpose))
        return body

    def assertGolden(self, name, markup, task=None):
        actual = self._normalise(markup, task).rstrip('\n') + '\n'
        path = os.path.join(GOLDEN_DIR, name + '.xml')
        expected = None
        if os.path.exists(path):
            with open(path, encoding='utf-8') as fh:
                expected = fh.read()
        if expected != actual:
            _logger.info('GOLDEN %s BEGIN\n%sGOLDEN %s END', name, actual, name)
        self.assertEqual(expected, actual, 'golden %s differs' % name)

    # ------------------------------------------------------------------
    # caller leg
    # ------------------------------------------------------------------
    def test_park(self):
        twiml = self.queue.render({'CallSid': 'CA_parity_park',
                                   'From': '+15550100'})
        task = self.Task.search([('caller_sid', '=', 'CA_parity_park')])
        self.assertGolden('park', twiml, task)

    def test_park_without_caller(self):
        self.assertGolden('park_without_caller', self.queue.render({}))

    def test_wait_loop_next_in_line(self):
        request = {'CallSid': 'CA_parity_wait1', 'From': '+15550100'}
        self.queue.render(request)
        wait = self.queue.render_wait_app(self.queue.id, request)
        self.assertGolden('wait_next_in_line', wait)

    def test_wait_loop_position(self):
        now = fields.Datetime.now()
        self._task('CA_parity_wait_a', entered_at=now - timedelta(seconds=30))
        self._task('CA_parity_wait_b', entered_at=now)
        wait = self.queue.render_wait_app(
            self.queue.id, {'CallSid': 'CA_parity_wait_b'})
        self.assertGolden('wait_position', wait)

    def test_callback_offer(self):
        self.queue.callback_offer_audio_id = self._tts(
            'Parity offer', 'Press 1 for a callback.')
        task = self._task('CA_parity_offer')
        self.assertGolden(
            'callback_offer', self._redirect_markup(task, 'callback_offer'), task)

    # ------------------------------------------------------------------
    # overflow
    # ------------------------------------------------------------------
    def test_overflow_voicemail(self):
        self.queue.overflow_action = 'voicemail'
        task = self._task('CA_parity_vm')
        self.assertGolden(
            'overflow_voicemail', self._redirect_markup(task, 'overflow'), task)

    def test_overflow_hangup(self):
        self.queue.overflow_action = 'hangup'
        task = self._task('CA_parity_hangup')
        self.assertGolden(
            'overflow_hangup', self._redirect_markup(task, 'overflow'), task)

    def test_overflow_callback(self):
        self.queue.overflow_action = 'callback'
        task = self._task('CA_parity_cb')
        self.assertGolden(
            'overflow_callback', self._redirect_markup(task, 'overflow'), task)

    # ------------------------------------------------------------------
    # agent leg
    # ------------------------------------------------------------------
    def _offer_twiml(self, task):
        res = self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id, 'agent_id': self.agent.id,
            'timeout_at': fields.Datetime.now() + timedelta(seconds=30)})
        client = MagicMock()
        client.calls.create.side_effect = [
            SimpleNamespace(sid='CA_parity_leg_1'),
            SimpleNamespace(sid='CA_parity_leg_2'),
        ]
        with patch.object(type(self.env['connect.settings']), 'get_client',
                          return_value=client):
            self.assertTrue(
                self.env['connect.dispatcher']._dial_agent_standard(res))
        calls = client.calls.create.call_args_list
        self.assertEqual([c.kwargs['to'] for c in calls], [
            'sip:%s' % self.connect_user.uri,
            'client:%s' % self.connect_user.uri])
        return calls[0].kwargs['twiml']

    def test_offer(self):
        task = self._task('CA_parity_offer_leg')
        self.assertGolden('offer', self._offer_twiml(task), task)

    def test_offer_whisper_recorded(self):
        self.queue.write({
            'record_calls': True,
            'whisper_audio_id': self._tts(
                'Parity whisper', 'Call from {queue_name}, {priority}.').id,
        })
        task = self._task('CA_parity_whisper')
        self.assertGolden('offer_whisper_recorded', self._offer_twiml(task), task)

    # ------------------------------------------------------------------
    # campaign
    # ------------------------------------------------------------------
    def _callout(self, **vals):
        self.env.company.name = 'Parity Company'
        return self.env['connect.callout'].sudo().create({
            'name': 'Parity callout',
            'message_audio_id': self._tts('Parity message', 'Hello from parity.').id,
            'closing_audio_id': self._tts('Parity closing', 'Goodbye.').id,
            **vals,
        })

    def test_callout_render_gather(self):
        callout = self._callout(gather_input=True)
        self.assertGolden('callout_gather', callout.render())

    def test_callout_render_announcement(self):
        callout = self._callout(gather_input=False)
        self.assertGolden('callout_announcement', callout.render())

    def test_callout_action(self):
        callout = self._callout(gather_input=True)
        self.env['connect.callout_contact'].sudo().create({
            'callout': callout.id, 'phone_number': '+15550111',
            'call_sid': 'CA_parity_callout'})
        response = self.env['connect.callout'].on_callout_action(
            {'CallSid': 'CA_parity_callout', 'Digits': '1'})
        self.assertGolden('callout_action', response)
