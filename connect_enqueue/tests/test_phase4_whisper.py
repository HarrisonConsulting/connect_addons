# -*- coding: utf-8 -*-
"""Whisper TwiML / token resolution test.

The whisper audio is a connect.audio is_dynamic=True record bound to
connect.task; render() should substitute {queue_id.name} etc.
"""

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase4Whisper(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({'name': 'WhisperQ'})

    def test_whisper_audio_is_assignable(self):
        whisper = self.env.ref(
            'connect_enqueue.audio_whisper_default',
            raise_if_not_found=False)
        if not whisper:
            self.skipTest('Whisper default audio not seeded')
        self.queue.write({'whisper_audio_id': whisper.id})
        self.assertEqual(self.queue.whisper_audio_id.id, whisper.id)
        self.assertTrue(whisper.is_dynamic)

    def test_callback_offer_audio_is_assignable(self):
        offer = self.env.ref(
            'connect_enqueue.audio_callback_offer',
            raise_if_not_found=False)
        if not offer:
            self.skipTest('Callback offer default audio not seeded')
        self.queue.write({'callback_offer_audio_id': offer.id})
        self.assertEqual(self.queue.callback_offer_audio_id.id, offer.id)

    def test_render_whisper_xml_empty_when_unset(self):
        """no whisper_audio_id → empty XML (don't emit an empty <Play>)."""
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSw1',
            'caller_number': '+12025550109',
        })
        xml = self.env['connect.dispatcher']._render_whisper_xml(task)
        self.assertEqual(xml, '')

    def test_render_whisper_xml_substitutes_tokens(self):
        """Tokens {queue_name}, {caller_number_spoken}, {priority},
        {caller_name} resolve through the whisper template."""
        whisper = self.env.ref(
            'connect_enqueue.audio_whisper_default',
            raise_if_not_found=False)
        if not whisper:
            self.skipTest('Whisper default audio not seeded')
        self.queue.write({'whisper_audio_id': whisper.id})
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSw2',
            'caller_number': '5551234',
            # Base priority — the rule engine derives effective_priority
            # from it, and >= 100 renders the VIP whisper segment.
            'priority': 100,
        })
        xml = self.env['connect.dispatcher']._render_whisper_xml(task)
        # twilio_tts → <Say> branch.
        self.assertIn('<Say>', xml)
        self.assertIn('VIP', xml)
        self.assertIn('5 5 5 1 2 3 4', xml)  # digit-by-digit
        self.assertIn('WhisperQ', xml)
