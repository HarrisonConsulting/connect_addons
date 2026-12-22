# -*- coding: utf-8 -*-
from datetime import datetime
from unittest.mock import MagicMock, patch

from odoo.tests import tagged

from odoo.addons.connect.tools.contact_contract import ContactRefused, open_admission

from .common_contact import TwilioContactCommon

PERSON = '+12025550611'
LINE = '+12025550699'
# A Wednesday, 10:00 in New York.
WEDNESDAY_TEN = datetime(2026, 12, 23, 15, 0)


@tagged('post_install', '-at_install')
class TestTwilioAiCall(TwilioContactCommon):
    """A Twilio call dialed under an AI admission is decided as an AI call."""

    def setUp(self):
        super().setUp()
        self.line(LINE)
        self.partner = self.env['res.partner'].create({
            'name': 'AI callee', 'phone': PERSON, 'tz': 'America/New_York'})
        self.Gate = self.env['connect.contact.gate']

    def dial(self, request):
        with self.license_ok(), self.carrier() as sent, open_admission(request):
            self.client().calls.create(to=PERSON, from_=LINE, twiml='<Response><Say>Hi</Say></Response>')
        return sent

    def test_carrier_request_keeps_the_ai_channel(self):
        self.env['connect.contact.consent'].create({
            'partner_id': self.partner.id, 'phone_e164': PERSON, 'kind': 'informational',
            'source': 'manual', 'wording': 'Yes, an AI may call me.'})
        with patch.object(type(self.Gate), '_now', return_value=WEDNESDAY_TEN):
            request = self.Gate._ai_call_request(PERSON, self.partner, category='transactional')
            sent = self.dial(request)
        self.assertEqual(len(sent), 1)
        row = self.decisions(origin_key='twilio')[-1]
        self.assertEqual((row.channel, row.verdict), ('ai_voice', 'allow'))

    def test_carrier_request_without_consent_is_not_dialed(self):
        with patch.object(type(self.Gate), '_now', return_value=WEDNESDAY_TEN):
            request = self.Gate._ai_call_request(PERSON, self.partner, category='transactional')
            try:
                self.dial(request)
            except ContactRefused as refused:
                self.assertEqual(refused.decision['code'], 'consent_missing')
            else:
                self.fail('the AI call was dialed')
        self.assertEqual(self.sent, [])

    def recheck_at_answer(self):
        client = MagicMock()
        with patch.object(type(self.Gate), '_now', return_value=WEDNESDAY_TEN), \
                patch.object(type(self.env['connect.settings']), 'get_client', return_value=client):
            decision = self.env['connect.call']._ai_answer_recheck(
                'CA_answer', PERSON, partner=self.partner, category='transactional',
                origin_key='connect_twilio')
        return decision, client

    def test_answer_after_withdrawal_hangs_up(self):
        consent = self.env['connect.contact.consent'].create({
            'partner_id': self.partner.id, 'phone_e164': PERSON, 'kind': 'informational',
            'source': 'manual', 'wording': 'Yes, an AI may call me.'})
        consent._revoke('asked staff while it rang')
        decision, client = self.recheck_at_answer()
        self.assertEqual(decision['code'], 'consent_revoked')
        client.calls.assert_called_once_with('CA_answer')
        client.calls.return_value.update.assert_called_once_with(status='completed')

    def test_answer_with_consent_keeps_the_call(self):
        self.env['connect.contact.consent'].create({
            'partner_id': self.partner.id, 'phone_e164': PERSON, 'kind': 'informational',
            'source': 'manual', 'wording': 'Yes, an AI may call me.'})
        decision, client = self.recheck_at_answer()
        self.assertEqual(decision['verdict'], 'allow')
        client.calls.assert_not_called()
