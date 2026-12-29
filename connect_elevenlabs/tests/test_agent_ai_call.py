# -*- coding: utf-8 -*-
from datetime import datetime
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import ElevenLabsTestCase

CALLEE = '+12025550177'
# A Wednesday, 10:00 in Los Angeles.
WEDNESDAY_TEN = datetime(2026, 12, 23, 18, 0)


@tagged('post_install', '-at_install')
class TestAgentAiCall(ElevenLabsTestCase):
    """The agent joins a call only behind the disclosure, and an outgoing call
    only behind the contact gate."""

    def setUp(self):
        super().setUp()
        self.partner = self.env['res.partner'].create({
            'name': 'Agent callee', 'phone': CALLEE, 'tz': 'America/Los_Angeles'})
        self.agent = self.env['connect.elevenlabs_agent'].new({'name': 'Disclosing agent'})
        self.Gate = type(self.env['connect.contact.gate'])

    def render(self, call):
        channel = call.channels[:1]
        with patch.object(self.Gate, '_now', return_value=WEDNESDAY_TEN):
            return str(self.agent.render({'CallSid': channel.sid}))

    def test_outgoing_call_without_consent_hangs_up(self):
        call = self._create_test_call(
            direction='outgoing', called=CALLEE, partner=self.partner.id, create_channel=True)
        twiml = self.render(call)
        self.assertNotIn('<Connect>', twiml)
        self.assertIn('<Hangup', twiml)
        row = self.env['connect.contact.decision'].sudo().search(
            [('channel', '=', 'ai_voice'), ('res_model', '=', 'connect.call'), ('res_id', '=', call.id)])
        self.assertEqual((row.verdict, row.code), ('deny', 'consent_missing'))
        self.assertTrue(self.partner.message_ids.filtered(lambda m: 'consent_missing' in (m.body or '')))
        self.assertFalse(call.ai_disclosed_at)

    def test_outgoing_call_with_consent_discloses_first(self):
        consent = self.env['connect.contact.consent'].create({
            'partner_id': self.partner.id, 'phone_e164': CALLEE, 'kind': 'marketing',
            'source': 'contract', 'wording': 'An AI may call me about my account.'})
        call = self._create_test_call(
            direction='outgoing', called=CALLEE, partner=self.partner.id, create_channel=True)
        twiml = self.render(call)
        self.assertIn('<Connect>', twiml)
        first = min(i for i in (twiml.find('<Say'), twiml.find('<Play')) if i >= 0)
        self.assertLess(first, twiml.index('<Connect>'))
        self.assertEqual(call.ai_consent_id, consent)
        self.assertEqual(call.ai_disclosure_text, self.env.company._connect_ai_disclosure())

    def test_inbound_call_discloses_first(self):
        call = self._create_test_call(direction='incoming', create_channel=True)
        twiml = self.render(call)
        first = min(i for i in (twiml.find('<Say'), twiml.find('<Play')) if i >= 0)
        self.assertLess(first, twiml.index('<Connect>'))
        self.assertFalse(self.env['connect.contact.decision'].sudo().search(
            [('channel', '=', 'ai_voice'), ('res_id', '=', call.id), ('res_model', '=', 'connect.call')]))

    def test_inbound_disclosure_follows_the_toggle(self):
        self.env.company.connect_ai_disclose_inbound = False
        call = self._create_test_call(direction='incoming', create_channel=True)
        twiml = self.render(call)
        self.assertTrue(twiml.split('<Response>', 1)[-1].lstrip().startswith('<Connect>'))

    def test_a_disclosure_whose_audio_fails_is_spoken(self):
        call = self._create_test_call(direction='incoming', create_channel=True)
        with patch.object(type(self.env['connect.audio']), 'play_on', side_effect=UserError('no audio')):
            twiml = self.render(call)
        self.assertLess(twiml.index(self.env.company._connect_ai_disclosure()), twiml.index('<Connect>'))

    def test_a_call_whose_disclosure_cannot_be_given_ends_politely(self):
        call = self._create_test_call(direction='incoming', create_channel=True)
        with patch.object(type(self.env['res.company']), '_connect_ai_disclosure', return_value=''), \
                self.assertLogs('odoo.addons.connect_elevenlabs.models.agent', 'ERROR'):
            twiml = self.render(call)
        self.assertNotIn('<Connect>', twiml)
        self.assertLess(twiml.index('Goodbye'), twiml.index('<Hangup'))
        self.assertFalse(call.ai_disclosed_at)

    def test_removed_paths_are_gone(self):
        self.assertNotIn('connect.elevenlabs_phone_registration', self.env)
        self.assertFalse(hasattr(type(self.env['connect.elevenlabs_agent']), 'transfer_test'))
