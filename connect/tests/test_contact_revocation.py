# -*- coding: utf-8 -*-
from odoo.tests import tagged

from ..models.contact_revocation import classify
from ..tools.contact_contract import ContactRefused
from .common_contact import ContactCommon

PERSON = '+12025550301'
LINE_A = '+12025550391'
LINE_B = '+12025550392'


@tagged('post_install', '-at_install')
class TestContactRevocation(ContactCommon):

    def test_classifier_words(self):
        self.assertEqual(classify('STOP'), ('revoke', 'stop'))
        self.assertEqual(classify(' Stop! '), ('revoke', 'stop'))
        self.assertEqual(classify('UNSUBSCRIBE'), ('revoke', 'unsubscribe'))
        self.assertEqual(classify('start'), ('restore', 'start'))
        self.assertEqual(classify('Yes'), ('restore', 'yes'))
        self.assertEqual(classify('please stop texting me'), ('revoke', ''))
        self.assertEqual(classify('wrong number'), ('wrong_number', ''))
        self.assertEqual(classify('I will stop by later'), ('ambiguous', ''))
        self.assertEqual(classify('See you at noon'), ('other', ''))
        self.assertEqual(classify('HELP'), ('help', 'help'))

    def test_intake_is_recorded_once_and_keeps_no_number(self):
        first = self.revoke(PERSON, LINE_A, 'STOP', external_id='SMonce')
        again = self.revoke(PERSON, LINE_A, 'STOP', external_id='SMonce')
        self.assertEqual(first, again)
        self.assertEqual(first.subject_commitment, self.subject(PERSON))
        self.assertNotIn(PERSON, str(first.read()[0]))
        self.assertFalse(self.revoke(PERSON, LINE_A, 'See you at noon'))

    def test_reach_observed_until_class_enforced(self):
        self.revoke(PERSON, LINE_A, 'STOP')
        observed = self.gate._decide(self.request(to=PERSON), raising=True)
        self.assertEqual(observed['verdict'], 'allow')
        self.assertEqual(observed['would_verdict'], 'deny')
        self.assertEqual((observed['code'], observed['deny_class']), ('revocation_reach', 'revocation_reach'))
        self.set_state('revocation_reach', 'enforce')
        with self.assertRaises(ContactRefused) as caught:
            self.gate._decide(self.request(to=PERSON), raising=True)
        self.assertEqual(caught.exception.decision['code'], 'revocation_reach')
        change = self.decisions(kind='enforcement_change')[-1]
        self.assertEqual(change.detail, {'class': 'revocation_reach', 'before': 'observe', 'after': 'enforce'})

    def test_stop_blocks_every_channel_when_reach_enforced(self):
        self.revoke(PERSON, LINE_A, 'STOP')
        self.set_state('revocation_reach', 'enforce')
        for origin, channel in (('iap', 'sms'), ('elsewhere', 'call'), ('elsewhere', 'whatsapp')):
            decision = self.gate._decide(self.request(origin=origin, channel=channel, to=PERSON))
            self.assertEqual(decision['verdict'], 'deny', channel)

    def test_natural_language_recorded_and_observed(self):
        row = self.revoke(PERSON, LINE_A, 'please stop texting me')
        self.assertEqual((row.kind, row.classifier), ('natural', 'revoke'))
        decision = self.gate._decide(self.request(to=PERSON))
        self.assertEqual(decision['verdict'], 'allow')
        self.assertIn(('revocation_reach', 'revocation_reach'), self.hits(decision))

    def test_yes_does_not_restore(self):
        self.revoke(PERSON, LINE_A, 'STOP')
        self.revoke(PERSON, LINE_A, 'YES')
        self.assertIn(('revocation_reach', 'revocation_reach'), self.hits(self.gate._decide(self.request(to=PERSON))))
        self.revoke(PERSON, LINE_B, 'START')
        self.assertIn(('revocation_reach', 'revocation_reach'), self.hits(self.gate._decide(self.request(to=PERSON))))
        self.revoke(PERSON, LINE_A, 'START')
        self.assertNotIn(('revocation_reach', 'revocation_reach'), self.hits(self.gate._decide(self.request(to=PERSON))))

    def test_missing_commitment_key_is_observed_off_honoured_paths(self):
        self.env['ir.config_parameter'].sudo().set_param('connect.contact_commitment_key', False)
        with self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR'):
            decision = self.gate._decide(self.request(to=PERSON))
        self.assertEqual(decision['verdict'], 'allow')
        self.assertIn(('gate_error', 'revocation_reach'), self.hits(decision))
