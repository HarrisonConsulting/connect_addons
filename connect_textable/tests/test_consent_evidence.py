"""A consent given on a public web page records the disclosure text and the
visit it came from, only the server writes it, and the ledger keeps it. No
request leaves the process."""
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

from .common import CONTACT, SENDER_A, SENDER_B, TextableFixtureMixin

SHA = 'a' * 64
EVIDENCE = {
    'disclosure_ref': 'connect.provisioning.disclosure,7',
    'disclosure_version': 3,
    'disclosure_sha256': SHA,
    'evidence_url': 'https://example.test/sms-opt-in/12',
    'evidence_ip': '203.0.113.7',
    'evidence_user_agent': 'Mozilla/5.0 (X11; Linux x86_64) Test',
    'campaign_ref': 'connect.provisioning.campaign,12',
}
NEW_FIELDS = tuple(EVIDENCE)


@tagged('post_install', '-at_install')
class TestConsentEvidence(TextableFixtureMixin, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._textable_fixtures()
        cls.Consent = cls.env['connect.contact.consent']
        cls.connect_admin = new_test_user(
            cls.env, login='consent-evidence-admin-%s' % cls.run_tag,
            groups='base.group_user,connect.group_admin')
        cls.system_admin = new_test_user(
            cls.env, login='consent-evidence-system-%s' % cls.run_tag,
            groups='base.group_user,base.group_system,connect.group_admin')

    def _grant(self, numbers=None, phone=CONTACT, category='marketing', **evidence):
        numbers = numbers or self.number_a | self.number_b
        return self.Consent._grant_web_form(
            numbers.ids, phone, category, dict(EVIDENCE, **evidence))

    def _rows(self, number, phone=CONTACT):
        return self.Consent.search([('textable_number_id', '=', number.id), ('phone_e164', '=', phone)])

    def _vals(self, **extra):
        return {
            'channel_scope': 'sms', 'phone_e164': CONTACT,
            'textable_number_id': self.number_a.id, 'kind': 'informational',
            'source': 'web_form', 'evidence_ref': 'Agreed on the booking page.',
            'wording': 'Yes, text me.', **EVIDENCE, **extra}

    # ------------------------------------------------------------------
    # _grant_web_form
    # ------------------------------------------------------------------

    def test_a_web_form_grant_records_every_evidence_field_once_per_number(self):
        consents = self._grant()
        self.assertEqual(len(consents), 2)
        self.assertEqual(consents.mapped('textable_number_id'), self.number_a | self.number_b)
        for consent in consents:
            self.assertEqual(consent.phone_e164, CONTACT)
            self.assertEqual(consent.kind, 'marketing')
            self.assertEqual(consent.source, 'web_form')
            self.assertEqual(consent.state, 'granted')
            for name, value in EVIDENCE.items():
                self.assertEqual(consent[name], value, name)
            self.assertIn(EVIDENCE['evidence_url'], consent.evidence_ref)
            self.assertIn(SHA, consent.evidence_ref)

    def test_a_web_form_grant_formats_the_phone_and_takes_the_category(self):
        consents = self._grant(self.number_a, phone='(202) 555-0147', category='transactional')
        self.assertEqual(consents.phone_e164, CONTACT)
        self.assertEqual(consents.kind, 'informational')

    def test_a_standing_consent_is_returned_and_never_overwritten(self):
        first = self._grant(self.number_a)
        again = self._grant(self.number_a, disclosure_sha256='b' * 64,
                            evidence_ip='203.0.113.99')
        self.assertEqual(again, first)
        self.assertEqual(len(self._rows(self.number_a)), 1)
        self.assertEqual(first.disclosure_sha256, SHA)
        self.assertEqual(first.evidence_ip, '203.0.113.7')

    def test_only_the_number_without_a_standing_consent_gets_a_row(self):
        on_a = self._grant(self.number_a)
        both = self._grant()
        self.assertEqual(len(both), 2)
        self.assertIn(on_a, both)
        self.assertEqual(len(self._rows(self.number_a)), 1)
        self.assertEqual(len(self._rows(self.number_b)), 1)

    def test_a_revoked_consent_is_replaced_by_a_new_row(self):
        first = self._grant(self.number_a)
        first.action_revoke()
        second = self._grant(self.number_a)
        self.assertNotEqual(second, first)
        self.assertEqual(second.state, 'granted')
        self.assertEqual(first.state, 'revoked')

    def test_only_the_superuser_records_a_web_form_grant(self):
        before = self.Consent.search_count([])
        for user in (self.connect_admin, self.system_admin):
            with self.assertRaises(AccessError):
                self.Consent.with_user(user)._grant_web_form(
                    self.number_a.ids, CONTACT, 'marketing', EVIDENCE)
        self.assertEqual(self.Consent.search_count([]), before)

    def test_a_web_form_grant_needs_a_known_category_and_a_number(self):
        with self.assertRaises(ValidationError):
            self.Consent._grant_web_form(self.number_a.ids, CONTACT, 'promotional', EVIDENCE)
        with self.assertRaises(ValidationError):
            self.Consent._grant_web_form([], CONTACT, 'marketing', EVIDENCE)
        with self.assertRaises(ValidationError):
            self.Consent._grant_web_form([0], CONTACT, 'marketing', EVIDENCE)

    def test_a_web_form_grant_missing_evidence_is_refused_whole(self):
        for name in ('disclosure_sha256', 'disclosure_ref', 'evidence_url', 'evidence_ip',
                     'evidence_user_agent'):
            evidence = dict(EVIDENCE)
            del evidence[name]
            with self.assertRaises(ValidationError, msg=name):
                self.Consent._grant_web_form(
                    (self.number_a | self.number_b).ids, CONTACT, 'marketing', evidence)
        self.assertFalse(self._rows(self.number_a))
        self.assertFalse(self._rows(self.number_b))

    # ------------------------------------------------------------------
    # the constraint and the ledger
    # ------------------------------------------------------------------

    def test_a_web_form_consent_needs_each_required_evidence_field(self):
        self.assertTrue(self.Consent.create(self._vals()))
        for name in ('disclosure_sha256', 'disclosure_ref', 'evidence_url', 'evidence_ip',
                     'evidence_user_agent'):
            for blank in (False, '', '  '):
                with self.assertRaises(ValidationError, msg='%s=%r' % (name, blank)):
                    self.Consent.create(self._vals(textable_number_id=self.number_b.id, **{name: blank}))

    def test_a_web_form_consent_without_a_hash_is_refused(self):
        vals = self._vals()
        del vals['disclosure_sha256']
        with self.assertRaises(ValidationError) as raised:
            self.Consent.create(vals)
        self.assertIn('SHA-256', str(raised.exception))

    def test_other_sources_need_none_of_the_web_form_evidence(self):
        for number, source in zip((self.number_a, self.number_b), ('contract', 'import')):
            consent = self.Consent.create({
                'channel_scope': 'sms', 'phone_e164': CONTACT, 'textable_number_id': number.id,
                'kind': 'informational', 'source': source, 'wording': 'Yes, text me.'})
            self.assertFalse(consent.disclosure_sha256, source)

    def test_a_persons_create_cannot_write_the_evidence(self):
        before = self.Consent.search_count([])
        with self.assertRaises(ValidationError):
            self.Consent.with_user(self.connect_admin).create(self._vals())
        self.assertEqual(self.Consent.search_count([]), before)
        consent = self.Consent.with_user(self.connect_admin).create(
            dict(self._vals(), source='contract'))
        for name in NEW_FIELDS:
            self.assertFalse(consent.sudo()[name], name)

    def test_a_recorded_consent_keeps_its_evidence(self):
        consent = self._grant(self.number_a)
        for user in (self.connect_admin, self.system_admin):
            with self.assertRaises(UserError):
                consent.with_user(user).write({'evidence_ip': '203.0.113.8'})
        self.assertEqual(consent.evidence_ip, EVIDENCE['evidence_ip'])
        self.assertEqual(consent.disclosure_sha256, SHA)
