"""The rendered pages pass the opt-in form and terms rules of the compliance engine."""
from unittest.mock import patch

from odoo.tests import tagged

from odoo.addons.connect_provisioning.compliance import engine
from odoo.addons.connect_provisioning.tools import public_fetch

from .test_pages import OptinCase

CONSENT_BOX = 'name="sms_consent"'
RULES_UNDER_TEST = ('OF-', 'TM-')


@tagged('post_install', '-at_install')
class TestOptinFormRules(OptinCase):

    def setUp(self):
        super().setUp()
        self.publish_all()
        self.fetched = []

    def render_pages(self):
        """The pages the campaign cites, as the local server renders them, keyed by the address the rules fetch."""
        pages = {}
        for url, path in (
                (self.campaign.optin_url, '/sms-opt-in/%d' % self.campaign.id),
                (self.campaign.terms_url, '/sms-terms'),
                (self.campaign.privacy_policy_url, '/sms-privacy')):
            response = self.url_open(path)
            self.assertEqual(response.status_code, 200, path)
            pages[url] = response.text
        return pages

    def evaluate(self, pages):
        def fetch(url):
            self.fetched.append(url)
            markup = pages.get(url)
            return public_fetch.Fetched(200 if markup else 404, markup or '', url, '')
        with patch.object(public_fetch, 'fetch', fetch):
            findings = engine.evaluate(self.campaign)
        return findings.filtered(lambda f: f.rule_code.startswith(RULES_UNDER_TEST))

    def blocks(self, findings):
        return findings.filtered(lambda f: f.severity == 'block' and f.state == 'open')

    def test_the_rendered_pages_raise_no_block_finding(self):
        findings = self.evaluate(self.render_pages())
        self.assertIn(self.campaign.optin_url, self.fetched)
        self.assertIn(self.campaign.terms_url, self.fetched)
        blocks = self.blocks(findings)
        self.assertFalse(blocks, [(f.rule_code, f.message) for f in blocks])

    def test_the_rules_read_the_rendered_form(self):
        """A box that arrives checked in the same page is caught, so the pass above reads the real markup."""
        pages = self.render_pages()
        pages[self.campaign.optin_url] = pages[self.campaign.optin_url].replace(
            CONSENT_BOX, CONSENT_BOX + ' checked="checked"')
        blocks = self.blocks(self.evaluate(pages))
        self.assertEqual(blocks.mapped('rule_code'), ['OF-01'])

    def test_a_terms_page_without_the_text_is_caught(self):
        pages = self.render_pages()
        pages[self.campaign.terms_url] = pages[self.campaign.terms_url].replace(
            'Message and data rates may apply', 'Charges may apply')
        blocks = self.blocks(self.evaluate(pages))
        self.assertEqual(blocks.mapped('rule_code'), ['TM-02'])
