"""A submission of the opt-in form writes consent with its evidence, or writes nothing."""
import hashlib

from odoo.tests import tagged

from odoo.addons.connect_provisioning.tests.common import E164

from .test_pages import OptinCase

USER_AGENT = 'OptInTest/1.0 (fake browser)'


@tagged('post_install', '-at_install')
class TestOptinController(OptinCase):

    def setUp(self):
        super().setUp()
        self.publish_all()

    def assert_nothing_written(self):
        self.assertFalse(self.consents())

    def test_a_submission_records_one_consent_per_attached_number_with_every_evidence_field(self):
        numbers = self.attach_numbers()
        response = self.opt_in(phone='(312) 555-0147', headers={'User-Agent': USER_AGENT})
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers['Location'].endswith('/sms-opt-in/thanks'))
        self.assertEqual(self.captcha_actions, ['sms_opt_in'])
        consents = self.consents()
        self.assertEqual(consents.mapped('textable_number_id'), numbers)
        self.assertEqual(len(consents), 2)
        page = '%s/sms-opt-in/%d' % (self.base_url(), self.campaign.id)
        for consent in consents:
            self.assertEqual(consent.phone_e164, '+13125550147')
            self.assertEqual(consent.source, 'web_form')
            self.assertEqual(consent.kind, 'informational')
            self.assertTrue(consent.granted_at)
            self.assertEqual(consent.disclosure_ref, 'connect.provisioning.disclosure,%d' % self.optin.id)
            self.assertEqual(consent.disclosure_version, self.optin.version)
            self.assertEqual(consent.disclosure_sha256, self.optin.sha256)
            self.assertEqual(
                consent.disclosure_sha256, hashlib.sha256(self.optin.body_text.encode('utf-8')).hexdigest())
            self.assertEqual(consent.evidence_url, page)
            self.assertEqual(consent.evidence_ip, '127.0.0.1')
            self.assertEqual(consent.evidence_user_agent, USER_AGENT)
            self.assertEqual(consent.campaign_ref, 'connect.provisioning.campaign,%d' % self.campaign.id)

    def test_the_evidence_page_address_drops_the_query_string(self):
        self.attach_numbers(E164)
        self.opt_in(path='/sms-opt-in/%d?utm_source=flyer' % self.campaign.id)
        consent = self.consents()
        self.assertEqual(len(consent), 1)
        self.assertEqual(consent.evidence_url, '%s/sms-opt-in/%d' % (self.base_url(), self.campaign.id))

    def test_a_marketing_campaign_records_a_marketing_consent(self):
        self.campaign.write({'use_case': 'MARKETING'})
        self.attach_numbers(E164)
        self.opt_in()
        consent = self.consents()
        self.assertEqual(len(consent), 1)
        self.assertEqual(consent.kind, 'marketing')
        self.assertTrue(consent.evidence_ref)

    def test_the_same_phone_twice_keeps_one_standing_consent_per_number(self):
        numbers = self.attach_numbers()
        self.assertEqual(self.opt_in().status_code, 303)
        self.assertEqual(self.opt_in().status_code, 303)
        self.assertEqual(len(self.consents()), len(numbers))

    def test_a_submission_without_the_box_ticked_writes_nothing(self):
        self.attach_numbers()
        response = self.opt_in(consent=False)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Tick the box to agree', response.text)
        self.assert_nothing_written()

    def test_a_phone_that_is_not_a_us_mobile_number_writes_nothing(self):
        self.attach_numbers()
        for phone in ('abc', '12345', '+442071838750', ''):
            with self.subTest(phone=phone):
                response = self.opt_in(phone=phone)
                self.assertEqual(response.status_code, 200)
                self.assertIn('Enter a US mobile number', response.text)
        self.assert_nothing_written()

    def test_a_refused_captcha_writes_nothing(self):
        self.attach_numbers()
        response = self.opt_in(passes=False)
        self.assertEqual(response.status_code, 200)
        self.assertIn('could not confirm that you are a person', response.text)
        self.assert_nothing_written()

    def test_a_post_without_the_csrf_token_writes_nothing(self):
        self.attach_numbers()
        response = self.opt_in(token=False)
        self.assertEqual(response.status_code, 400)
        self.assert_nothing_written()

    def test_a_campaign_with_no_attached_number_shows_the_notice_and_writes_nothing(self):
        response = self.opt_in()
        self.assertEqual(response.status_code, 200)
        self.assertIn('Sign-ups open once texting is live', response.text)
        self.assert_nothing_written()

    def test_a_submission_is_refused_while_reCAPTCHA_has_no_secret_key(self):
        self.attach_numbers()
        for enabled, key in ((True, ''), (False, 'test-private-key')):
            self.set_captcha_keys(enabled=enabled, private_key=key)
            with self.subTest(enabled=enabled, key=key):
                response = self.opt_in()
                self.assertEqual(response.status_code, 200)
                self.assertIn('Sign-ups are not open yet', response.text)
                self.assertEqual(self.captcha_actions, [])
                self.assert_nothing_written()

    def record_ip(self, phone, headers):
        self.opt_in(phone=phone, headers=headers)
        return self.consents().filtered(lambda c: c.phone_e164 == phone).evidence_ip

    def set_proxy(self, header='CF-Connecting-IP', networks=''):
        params = self.env['ir.config_parameter'].sudo()
        params.set_param('connect_provisioning_website.trusted_proxy_header', header)
        params.set_param('connect_provisioning_website.trusted_proxy_networks', networks)

    def test_the_proxy_header_is_ignored_unless_configured_and_sent_by_a_proxy_network(self):
        self.attach_numbers(E164)
        sent = {'CF-Connecting-IP': '203.0.113.9'}
        self.assertEqual(self.record_ip('+13125550147', sent), '127.0.0.1')

        self.set_proxy(networks='')
        self.assertEqual(self.record_ip('+13125550148', sent), '127.0.0.1')

        # The local test client is not inside this network, so the header is a stranger's claim.
        self.set_proxy(networks='198.51.100.0/24, not-a-network')
        self.assertEqual(self.record_ip('+13125550149', sent), '127.0.0.1')

        self.set_proxy(networks='198.51.100.0/24, 127.0.0.0/8')
        self.assertEqual(self.record_ip('+13125550150', sent), '203.0.113.9')
        self.assertEqual(
            self.record_ip('+13125550151', {'CF-Connecting-IP': 'not-an-address'}), '127.0.0.1')
        self.assertEqual(self.record_ip('+13125550152', {}), '127.0.0.1')

    def test_a_forwarded_list_is_read_from_the_right_past_the_proxies(self):
        self.attach_numbers(E164)
        self.set_proxy(header='X-Forwarded-For', networks='127.0.0.0/8, 10.0.0.0/8')
        forged = {'X-Forwarded-For': '198.51.100.1, 203.0.113.50, 10.0.0.5'}
        self.assertEqual(self.record_ip('+13125550153', forged), '203.0.113.50')
        self.assertEqual(
            self.record_ip('+13125550154', {'X-Forwarded-For': '203.0.113.60'}), '203.0.113.60')
        self.assertEqual(
            self.record_ip('+13125550155', {'X-Forwarded-For': '10.0.0.5, 10.0.0.6'}), '127.0.0.1')
        self.assertEqual(
            self.record_ip('+13125550156', {'X-Forwarded-For': '203.0.113.70, junk'}), '127.0.0.1')
