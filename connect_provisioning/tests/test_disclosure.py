import hashlib

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged

from .common import BRAND, ProvisioningCase


@tagged('post_install', '-at_install')
class TestDisclosure(ProvisioningCase):

    def _draft(self, kind='sms_terms', body='<p>{brand} texts. {frequency}.</p>'):
        return self.env['connect.provisioning.disclosure'].create({'kind': kind, 'body': body})

    def test_the_templates_ship_as_drafts(self):
        drafts = self.env['connect.provisioning.disclosure'].search([('state', '=', 'draft')])
        self.assertEqual(set(drafts.mapped('kind')), {'privacy_sms', 'sms_terms', 'optin', 'call_terms'})
        self.assertFalse(self.env['connect.provisioning.disclosure'].search([('state', '=', 'published')]))

    def test_publishing_records_the_version_and_sha256(self):
        draft = self._draft()
        self.assertEqual(draft.state, 'draft')
        draft.with_user(self.manager).action_publish()
        self.assertEqual(draft.state, 'published')
        self.assertTrue(draft.published_at)
        self.assertIn(BRAND, draft.body_text)
        self.assertEqual(draft.sha256, hashlib.sha256(draft.body_text.encode('utf-8')).hexdigest())
        self.assertGreaterEqual(draft.version, 2)

    def test_a_published_disclosure_is_immutable_and_its_hash_is_stable(self):
        disclosure = self._draft()
        disclosure.with_user(self.manager).action_publish()
        sha, text, version = disclosure.sha256, disclosure.body_text, disclosure.version
        for field, value in (('body', '<p>Changed.</p>'), ('body_text', 'Changed.'), ('sha256', 'x'),
                             ('version', 99), ('kind', 'optin')):
            with self.subTest(field=field), self.assertRaises(UserError):
                disclosure.with_user(self.manager).write({field: value})
        with self.assertRaises(UserError):
            disclosure.with_user(self.manager).unlink()
        self.env.invalidate_all()
        self.assertEqual((disclosure.sha256, disclosure.body_text, disclosure.version), (sha, text, version))
        self.assertEqual(hashlib.sha256(disclosure.body_text.encode('utf-8')).hexdigest(), sha)

    def test_a_published_disclosure_cannot_return_to_draft(self):
        """The version and hash a consenter saw stay attached to the text they saw."""
        disclosure = self._draft()
        disclosure.with_user(self.manager).action_publish()
        sha, body = disclosure.sha256, disclosure.body
        with self.assertRaises(UserError):
            disclosure.with_user(self.manager).write({'state': 'draft'})
        with self.assertRaises(UserError):
            disclosure.with_user(self.manager).write({'state': 'retired'})
        self.assertEqual((disclosure.state, disclosure.sha256, disclosure.body), ('published', sha, body))

    def test_a_manager_cannot_publish_by_writing_the_state(self):
        draft = self._draft()
        with self.assertRaises(AccessError):
            draft.with_user(self.manager).write({'state': 'published', 'sha256': 'x'})
        self.assertEqual(draft.state, 'draft')
        created = self.env['connect.provisioning.disclosure'].with_user(self.manager).create({
            'kind': 'optin', 'body': '<p>x</p>', 'state': 'published', 'sha256': 'x'})
        self.assertEqual((created.state, created.sha256), ('draft', False))

    def test_a_brace_in_the_text_is_kept_and_a_placeholder_is_filled(self):
        draft = self._draft(body='<p>{brand} says {not a token} and a{b.</p><a href="{website}">site</a>')
        draft.with_user(self.manager).action_publish()
        self.assertIn('{not a token}', draft.body_text)
        self.assertIn('a{b.', draft.body_text)
        self.assertIn(BRAND, draft.body_text)
        self.assertNotIn('{brand}', draft.body)

    def test_the_body_is_sanitised(self):
        draft = self._draft(body='<p>Texts.</p><script>alert(1)</script>')
        self.assertNotIn('<script', draft.body)

    def test_a_new_version_retires_the_previous_one(self):
        first = self._draft()
        first.with_user(self.manager).action_publish()
        second = self._draft(body='<p>{brand} texts, version two.</p>')
        self.assertEqual(second.version, first.version + 1)
        second.with_user(self.manager).action_publish()
        self.assertEqual((first.state, second.state), ('retired', 'published'))
        published = self.env['connect.provisioning.disclosure'].search([
            ('kind', '=', 'sms_terms'), ('state', '=', 'published')])
        self.assertEqual(published, second)

    def test_new_version_copies_the_text_into_a_draft(self):
        first = self._draft()
        first.with_user(self.manager).action_publish()
        action = first.with_user(self.manager).action_new_version()
        copy = self.env['connect.provisioning.disclosure'].browse(action['res_id'])
        self.assertEqual((copy.state, copy.version, copy.kind), ('draft', first.version + 1, 'sms_terms'))
        self.assertFalse(copy.sha256)
        self.assertEqual(first.state, 'published')

    def test_only_a_manager_publishes(self):
        draft = self._draft()
        with self.assertRaises(AccessError):
            draft.with_user(self.user).action_publish()
        self.assertEqual(draft.state, 'draft')

    def test_an_empty_draft_is_not_published(self):
        with self.assertRaises(UserError):
            self._draft(body='<p><br/></p>').with_user(self.manager).action_publish()

    def test_a_published_row_is_unique_for_each_kind(self):
        """The database refuses two published rows of one kind, even around the publish action."""
        from psycopg2 import IntegrityError
        from odoo.tools import mute_logger
        first = self._draft()
        first.with_user(self.manager).action_publish()
        second = self._draft(body='<p>Other.</p>')
        with self.assertRaises(IntegrityError), mute_logger('odoo.sql_db'):
            second.write({'state': 'published'})
            self.env.flush_all()

    def test_the_company_privacy_url_wins_over_the_disclosure(self):
        brand = self.make_brand()
        campaign = self.make_campaign(brand)
        self.assertEqual(campaign.privacy_policy_url, self.company.connect_sms_privacy_url)
        self.company.connect_sms_privacy_url = False
        campaign.invalidate_recordset()
        self.assertEqual(campaign.privacy_policy_url, '')

    def test_a_new_company_gets_every_default_as_a_draft_once(self):
        Disclosure = self.env['connect.provisioning.disclosure']
        company = self.env['res.company'].create({'name': 'Defaults Co'})
        drafts = Disclosure.sudo().search([('company_id', '=', company.id)])
        self.assertEqual(sorted(drafts.mapped('kind')), ['call_terms', 'optin', 'privacy_sms', 'sms_terms'])
        self.assertEqual(set(drafts.mapped('state')), {'draft'})
        self.assertFalse(Disclosure._seed_defaults(company))

    def test_a_draft_takes_the_default_text_back(self):
        draft = self._draft(kind='call_terms', body='<p>Mine.</p>')
        draft.with_user(self.manager).action_use_default()
        self.assertIn('recorded and transcribed', draft.body)

    def test_an_own_page_must_be_https(self):
        for name in ('connect_sms_terms_url', 'connect_call_terms_url'):
            with self.subTest(field=name), self.assertRaises(ValidationError):
                self.company[name] = 'http://example.com/terms'
