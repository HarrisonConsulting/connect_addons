"""The public pages, the opt-in form markup, the computed addresses and the footer.

Everything runs against the local test server; no carrier or outside site is reached.
"""
import re
from contextlib import contextmanager
from unittest.mock import patch

from lxml import html as lxml_html

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, tagged

from odoo.addons.connect_provisioning.tests.common import (
    E164, OPTIN_DISCLOSURE, PRIVACY_HTML, TERMS_HTML, ProvisioningCase)

SECOND_E164 = '+13125550188'
FOOTER_VIEW = 'connect_provisioning_website.footer_sms_links'


@tagged('post_install', '-at_install')
class OptinCase(ProvisioningCase, HttpCase):
    """A brand and an open campaign of the main company, published texts on demand and a way to sign up."""

    def setUp(self):
        super().setUp()
        self.Disclosure = self.env['connect.provisioning.disclosure']
        self.Consent = self.env['connect.contact.consent']
        self.set_captcha_keys()
        self.brand = self.make_brand()
        self.campaign = self.make_campaign(self.brand, optin_published=True)
        self.captcha_actions = []
        self.numbers = self.env['connect.textable.number']

    def set_captcha_keys(self, enabled=True, private_key='test-private-key'):
        params = self.env['ir.config_parameter'].sudo()
        params.set_param('enable_recaptcha', str(enabled))
        params.set_param('recaptcha_private_key', private_key or '')

    @property
    def site_base(self):
        return self.company.website_id.get_base_url().rstrip('/')

    def publish(self, kind, body):
        draft = self.Disclosure.create({'kind': kind, 'body': body})
        draft.with_user(self.manager).action_publish()
        # The campaign's page addresses depend on what is published.
        self.env.invalidate_all()
        return draft

    def publish_all(self):
        self.privacy = self.publish('privacy_sms', PRIVACY_HTML)
        self.terms = self.publish('sms_terms', TERMS_HTML)
        self.optin = self.publish('optin', OPTIN_DISCLOSURE)

    def attach_numbers(self, *phones):
        """A Textable number for each phone, attached to the campaign by a done step."""
        for phone in phones or (E164, SECOND_E164):
            self.numbers |= self.env['connect.textable.number'].create({
                'name': 'Opt-in line %s' % phone, 'phone_number': phone,
                'textable_user_id': 'tx-%s' % phone, 'company_id': self.company.id,
                'campaign_state': 'approved', 'campaign_reference': 'CAMP-OPTIN',
                'campaign_use_case': 'transactional'})
            self.make_request(
                carrier='textable', action='packet', state='done', e164=phone,
                brand_id=self.brand.id, campaign_id=self.campaign.id,
                payload_frozen={'kind': 'number'}, done_at=fields.Datetime.now())
        return self.numbers

    @contextmanager
    def captcha(self, passes=True):
        def verify(model, action):
            self.captcha_actions.append(action)
            if not passes:
                raise UserError('The captcha was refused.')
        with patch.object(self.env.registry['ir.http'], '_verify_request_recaptcha_token', verify):
            yield

    def csrf_token(self, response):
        return re.search(r'name="csrf_token" value="([^"]+)"', response.text).group(1)

    def opt_in(self, phone='+13125550147', consent=True, token=True, passes=True, path=None, headers=None):
        """Load the form, then post it the way a browser does; the redirect is not followed."""
        url = path or '/sms-opt-in/%d' % self.campaign.id
        form = self.url_open(url)
        data = {'phone': phone}
        if consent:
            data['sms_consent'] = '1'
        if token:
            data['csrf_token'] = self.csrf_token(form)
        with self.captcha(passes):
            return self.url_open(url, data=data, headers=headers, allow_redirects=False)

    def consents(self):
        return self.Consent.search([('campaign_ref', '=', 'connect.provisioning.campaign,%d' % self.campaign.id)])


@tagged('post_install', '-at_install')
class TestPages(OptinCase):

    def test_terms_and_privacy_render_the_published_version_and_its_hash(self):
        self.publish_all()
        for path, disclosure, phrase in (
                ('/sms-terms', self.terms, 'Message and data rates may apply'),
                ('/sms-privacy', self.privacy, 'will not be shared with or sold to')):
            with self.subTest(path=path):
                response = self.url_open(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(phrase, response.text)
                self.assertIn('Version %d, SHA-256' % disclosure.version, response.text)
                self.assertIn(disclosure.sha256[:12], response.text)

    def test_the_pages_are_not_found_while_nothing_is_published(self):
        for path in ('/sms-terms', '/sms-privacy'):
            with self.subTest(path=path):
                self.assertEqual(self.url_open(path).status_code, 404)

    def test_a_draft_is_not_shown_and_a_new_version_replaces_the_old(self):
        self.publish_all()
        self.Disclosure.create({'kind': 'sms_terms', 'body': '<p>DRAFT-ONLY-TEXT</p>'})
        self.assertNotIn('DRAFT-ONLY-TEXT', self.url_open('/sms-terms').text)
        newer = self.publish('sms_terms', '<p>{brand} replacement terms.</p>')
        text = self.url_open('/sms-terms').text
        self.assertIn('replacement terms', text)
        self.assertNotIn('Message and data rates may apply', text)
        self.assertIn('Version %d, SHA-256' % newer.version, text)
        self.assertEqual(self.terms.state, 'retired')

    def test_the_calling_terms_page_appears_once_published(self):
        self.assertEqual(self.url_open('/call-terms').status_code, 404)
        published = self.publish('call_terms', '<p>{brand} records calls.</p>')
        response = self.url_open('/call-terms')
        self.assertEqual(response.status_code, 200)
        self.assertIn('records calls', response.text)
        self.assertIn(published.sha256[:12], response.text)

    def test_an_own_page_takes_the_place_of_the_published_one(self):
        self.publish_all()
        for path, name in (('/sms-terms', 'connect_sms_terms_url'), ('/sms-privacy', 'connect_sms_privacy_url'),
                           ('/call-terms', 'connect_call_terms_url')):
            with self.subTest(path=path):
                own = 'https://example.com/legal%s' % path
                self.company[name] = own
                response = self.url_open(path, allow_redirects=False)
                self.assertEqual((response.status_code, response.headers.get('Location')), (302, own))

    def test_an_own_page_naming_this_route_does_not_loop(self):
        self.publish_all()
        self.company.connect_sms_terms_url = 'https://example.com/sms-terms'
        self.assertEqual(self.url_open('/sms-terms', allow_redirects=False).status_code, 200)
        self.company.invalidate_recordset()
        self.assertEqual(self.campaign.terms_url, 'https://example.com/sms-terms')

    def test_the_opt_in_form_has_an_unchecked_optional_box_beside_the_disclosure(self):
        self.publish_all()
        response = self.url_open('/sms-opt-in/%d' % self.campaign.id)
        self.assertEqual(response.status_code, 200)
        page = lxml_html.fromstring(response.content)
        forms = [form for form in page.xpath('//form') if form.xpath('.//input[@type="tel"]')]
        self.assertEqual(len(forms), 1)
        self.assertEqual(forms[0].get('data-captcha'), 'sms_opt_in')
        self.assertEqual(len(forms[0].xpath('.//input[@name="csrf_token"]')), 1)
        boxes = forms[0].xpath('.//input[@type="checkbox"]')
        self.assertEqual([box.get('name') for box in boxes], ['sms_consent'])
        box = boxes[0]
        self.assertNotIn('checked', box.attrib)
        self.assertNotIn('required', box.attrib)
        container = box.getparent()
        text = ' '.join(container.text_content().split())
        for phrase in ('Message and data rates may apply', 'Reply HELP for help or STOP to cancel',
                       'Consent is not a condition of any purchase or service', self.brand.brand_name):
            self.assertIn(phrase, text)
        links = container.xpath('.//a/@href')
        self.assertIn(self.campaign.terms_url, links)
        self.assertIn(self.campaign.privacy_policy_url, links)

    def test_a_closed_campaign_or_a_missing_opt_in_text_is_not_found(self):
        self.assertEqual(self.url_open('/sms-opt-in/%d' % self.campaign.id).status_code, 404)
        self.publish_all()
        self.assertEqual(self.url_open('/sms-opt-in/%d' % self.campaign.id).status_code, 200)
        self.assertEqual(self.url_open('/sms-opt-in/2147483646').status_code, 404)
        self.campaign.optin_published = False
        self.assertEqual(self.url_open('/sms-opt-in/%d' % self.campaign.id).status_code, 404)

    def test_the_thanks_page_renders(self):
        response = self.url_open('/sms-opt-in/thanks')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Your agreement to receive text messages is recorded', response.text)

    def test_public_addresses_come_from_the_company_website(self):
        base = self.site_base
        self.assertTrue(base)
        self.publish_all()
        self.assertEqual(self.terms.public_url, base + '/sms-terms')
        self.assertEqual(self.privacy.public_url, base + '/sms-privacy')
        self.assertEqual(self.optin.public_url, '')
        self.assertEqual(self.campaign.terms_url, base + '/sms-terms')
        self.assertEqual(self.campaign.optin_url, '%s/sms-opt-in/%d' % (base, self.campaign.id))
        draft = self.Disclosure.create({'kind': 'sms_terms', 'body': '<p>Draft</p>'})
        self.assertEqual(draft.public_url, '')
        self.assertEqual(self.terms.state, 'published')

    def test_only_a_manager_opens_the_opt_in_page(self):
        with self.assertRaisesRegex(AccessError, 'opt-in page'):
            self.campaign.with_user(self.user).write({'optin_published': False})
        self.assertTrue(self.campaign.optin_published)
        self.campaign.with_user(self.manager).write({'optin_published': False})
        self.assertFalse(self.campaign.optin_published)

    def test_the_opt_in_page_cannot_be_opened_without_reCAPTCHA(self):
        self.campaign.optin_published = False
        for enabled, key in ((True, ''), (False, 'test-private-key')):
            self.set_captcha_keys(enabled=enabled, private_key=key)
            with self.subTest(enabled=enabled, key=key):
                with self.assertRaisesRegex(UserError, 'reCAPTCHA'), self.cr.savepoint():
                    self.campaign.write({'optin_published': True})
                with self.assertRaisesRegex(UserError, 'reCAPTCHA'), self.cr.savepoint():
                    self.make_campaign(self.brand, optin_published=True)
                self.assertFalse(self.campaign.optin_published)
        self.set_captcha_keys()
        self.campaign.write({'optin_published': True})
        self.assertTrue(self.campaign.optin_published)

    def test_the_footer_links_are_inactive_after_install_and_a_setting_turns_them_on(self):
        footer = self.env.ref(FOOTER_VIEW)
        self.assertFalse(footer.active)
        website = self.company.website_id
        settings = self.env['res.config.settings'].create({
            'website_id': website.id, 'connect_sms_footer_links': True})
        settings.set_values()
        self.assertTrue(website.with_context(website_id=website.id).is_view_active(FOOTER_VIEW))
        self.publish_all()
        self.assertIn('o_sms_footer_links', self.url_open('/sms-terms').text)

    def test_the_privacy_block_shows_the_published_clause(self):
        website = self.company.website_id
        render = self.env['ir.qweb']._render
        template = 'connect_provisioning_website.s_sms_privacy_clause'
        self.assertIn('appears here once a version is published', str(render(template, {'website': website})))
        self.publish_all()
        block = str(render(template, {'website': website}))
        self.assertIn('will not be shared with or sold to', block)
        self.assertIn('s_sms_privacy_clause', block)
