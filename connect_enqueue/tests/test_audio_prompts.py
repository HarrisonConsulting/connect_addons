# -*- coding: utf-8 -*-
"""Operator-managed caller-prompt rendering.

Every caller-audible <Say>/.say() is backed by a connect.audio record:
  - per-queue brandable prompts (greeting, position, callback confirmations)
    render via a per-queue *_audio_id field that falls back to a seeded
    global record and finally to a literal;
  - global/system prompts render by xmlid with a literal fallback.

These tests stay hermetic: queues have zero enabled agents (dispatch no-ops)
and twilio_tts audio is file-less (<Say>, no network/utterance file).
"""

from datetime import timedelta
from unittest.mock import patch

from twilio.twiml.voice_response import VoiceResponse

from odoo import fields
from odoo.tests import TransactionCase, tagged

from odoo.addons.connect_enqueue.controllers.webhooks import (
    QueueWebhookController,
)


@tagged('post_install', '-at_install')
class TestAudioPrompts(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({
            'name': 'AP Q', 'task_channel': 'voice',
        })
        cls.Task = cls.env['connect.task'].sudo()

    # ------------------------------------------------------------------
    # B1 — entry greeting renders on entry, BEFORE the <Dial><Conference>
    # ------------------------------------------------------------------
    def test_greeting_renders_on_entry(self):
        request = {'CallSid': 'CA_ap_greet', 'From': '+15551110001'}
        twiml = self.queue.render(request)
        # Seeded default greeting (twilio_tts) → <Say> before the conference.
        self.assertIn('Thank you for calling', twiml)
        self.assertLess(
            twiml.index('Thank you for calling'), twiml.index('<Dial>'),
            'greeting must play BEFORE the caller joins the conference')

    def test_greeting_uses_custom_queue_audio(self):
        audio = self.env['connect.audio'].create({
            'name': 'AP Greeting', 'source': 'twilio_tts',
            'static_text': 'Custom branded greeting here.',
        })
        self.queue.greeting_audio_id = audio.id
        request = {'CallSid': 'CA_ap_greet2', 'From': '+15551110002'}
        twiml = self.queue.render(request)
        self.assertIn('Custom branded greeting here.', twiml)
        self.assertNotIn('Thank you for calling', twiml)

    # ------------------------------------------------------------------
    # B1 — position line uses position_audio_id with the synthetic {position}
    # ------------------------------------------------------------------
    def test_position_uses_position_audio(self):
        # Two pending tasks so the second is position 2 (position > 1 path).
        t1 = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_ap_pos1',
            'entered_at': fields.Datetime.now() - timedelta(seconds=30),
        })
        t2 = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_ap_pos2',
            'entered_at': fields.Datetime.now(),
        })
        self.assertTrue(t1)  # keep ordering anchor referenced
        xml = self.queue._wait_hold_twiml(t2, announce_position=True)
        # {position} substituted in code; seeded default text used.
        self.assertIn('You are number 2 in the queue.', xml)

    def test_position_one_is_literal_next_in_line(self):
        t1 = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_ap_pos_one',
            'entered_at': fields.Datetime.now(),
        })
        xml = self.queue._wait_hold_twiml(t1, announce_position=True)
        self.assertIn('You are next in line.', xml)
        self.assertNotIn('You are number', xml)

    # ------------------------------------------------------------------
    # Literal fallback — an empty audio field never drops the prompt
    # ------------------------------------------------------------------
    def test_null_audio_falls_back_to_literal(self):
        empty = self.env['connect.audio']
        xml = self.queue._audio_verb_xml(empty, None, 'LITERAL HERE')
        self.assertEqual(xml, '<Say>LITERAL HERE</Say>')

    def test_play_prompt_literal_when_no_audio_no_seed(self):
        response = VoiceResponse()
        QueueWebhookController._play_prompt(
            response, self.env['connect.audio'], None, 'BARE LITERAL',
            env=self.env, seed_xmlid='connect_enqueue.does_not_exist')
        self.assertIn('BARE LITERAL', str(response))

    # ------------------------------------------------------------------
    # B2/B3 — a configured per-queue audio renders via its record
    # ------------------------------------------------------------------
    def test_play_prompt_uses_configured_audio(self):
        audio = self.env['connect.audio'].create({
            'name': 'AP Prompt', 'source': 'twilio_tts',
            'static_text': 'Configured prompt text.',
        })
        response = VoiceResponse()
        QueueWebhookController._play_prompt(response, audio, None, 'LITERAL')
        self.assertIn('Configured prompt text.', str(response))
        self.assertNotIn('LITERAL', str(response))

    def test_play_prompt_falls_back_to_seed(self):
        seed = self.env.ref('connect_enqueue.audio_pin_entry_prompt')
        response = VoiceResponse()
        QueueWebhookController._play_prompt(
            response, self.env['connect.audio'], None, 'LITERAL',
            env=self.env,
            seed_xmlid='connect_enqueue.audio_pin_entry_prompt')
        self.assertIn(seed.static_text.split('.')[0], str(response))

    # ------------------------------------------------------------------
    # B4 — global/system prompts render by xmlid with literal fallback
    # ------------------------------------------------------------------
    def test_global_prompt_renders_by_xmlid(self):
        out = QueueWebhookController._global_prompt_response(
            self.env, 'connect_enqueue.audio_sys_no_queue',
            'literal', hangup=True)
        self.assertIn('Sorry, no queue is available right now.', out)
        self.assertIn('<Hangup', out)

    def test_global_prompt_literal_when_seed_missing(self):
        out = QueueWebhookController._global_prompt_response(
            self.env, 'connect_enqueue.audio_does_not_exist',
            'GLOBAL FALLBACK', hangup=True, pause=None)
        self.assertIn('GLOBAL FALLBACK', out)

    # ------------------------------------------------------------------
    # B3 — overflow callback prompt is wired through the audio field
    # ------------------------------------------------------------------
    def test_overflow_callback_prompt_rendered(self):
        queue = self.env['connect.queue'].create({
            'name': 'AP Overflow', 'task_channel': 'voice',
            'overflow_action': 'callback', 'max_wait_time': 1,
        })
        task = self.Task.create({
            'queue_id': queue.id, 'caller_sid': 'CA_ap_of',
            'caller_number': '+15551110009',
        })
        with patch.object(type(self.Task), '_deliver_callback_pin',
                          return_value=None):
            out = queue._handle_queue_overflow(task)
        # The branch now mints a PIN and promises the PIN-rejoin
        # flow (seeded audio_callback_pin_saved), not the never-made
        # "You will receive a callback".
        self.assertIn('position in the queue has been saved', out)
        self.assertNotIn('You will receive a callback', out)
