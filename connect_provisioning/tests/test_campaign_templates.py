from odoo.tests import tagged

from odoo.addons.connect_provisioning.compliance import engine

from .common import BRAND, FakeAdapter, ProvisioningCase, VALUES, fill, E164, OPTIN_HTML, result

USE_CASES = (
    'CUSTOMER_CARE', 'ACCOUNT_NOTIFICATION', 'DELIVERY_NOTIFICATION', '2FA', 'MARKETING', 'MIXED', 'LOW_VOLUME')


@tagged('post_install', '-at_install')
class TestCampaignTemplates(ProvisioningCase):

    def _templates(self):
        return self.env['connect.provisioning.campaign.template'].search([])

    def test_there_is_one_template_for_each_use_case(self):
        self.assertEqual(sorted(self._templates().mapped('use_case')), sorted(USE_CASES))

    def test_a_template_renders_the_brand_name_and_stop(self):
        for template in self._templates():
            with self.subTest(use_case=template.use_case):
                values = template._render(dict(VALUES))
                for name in ('sample_1', 'sample_2', 'sample_3', 'help_message', 'optout_message', 'optin_message'):
                    self.assertIn(BRAND, values[name], name)
                self.assertIn('STOP', values['sample_1'] + values['sample_2'] + values['sample_3'])
                self.assertIn(VALUES['optin_url'], values['message_flow'])
                self.assertNotIn('{', ''.join(str(v) for v in values.values()))

    def test_a_missing_placeholder_renders_empty(self):
        template = self.env.ref('connect_provisioning.campaign_template_customer_care')
        values = template._render({'brand': 'Acme'})
        self.assertIn('Acme sends customer care', values['description'])
        self.assertNotIn('{optin_url}', values['description'])

    def test_a_mixed_template_names_its_sub_use_cases(self):
        template = self.env.ref('connect_provisioning.campaign_template_mixed')
        self.assertEqual(template._render(dict(VALUES))['sub_use_cases'], 'CUSTOMER_CARE,MARKETING')

    def test_every_template_gives_a_campaign_with_no_block_finding(self):
        brand = self.make_brand()
        Campaign = self.env['connect.provisioning.campaign']
        with self.terms_page():
            for template in self._templates():
                with self.subTest(use_case=template.use_case):
                    campaign = Campaign.create({
                        'company_id': self.company.id, 'brand_id': brand.id, 'carrier': 'textable',
                        'program_name': BRAND})
                    campaign._apply_template(template)
                    self.assertEqual(campaign.template_id, template)
                    self.assertEqual(campaign.use_case, template.use_case)
                    pages = self.site_pages(campaign)
                    with self.pages(pages):
                        engine.evaluate(campaign)
                    blocks = self.env['connect.provisioning.finding'].search([
                        ('res_model', '=', campaign._name), ('res_id', '=', campaign.id),
                        ('severity', '=', 'block'), ('state', '=', 'open')])
                    self.assertEqual(blocks.mapped('message'), [], blocks.mapped('rule_code'))

    def test_the_campaign_computes_its_embedded_flags_from_the_samples(self):
        brand = self.make_brand()
        campaign = self.make_campaign(brand)
        self.assertFalse(campaign.embedded_link)
        self.assertFalse(campaign.embedded_phone)
        campaign.sample_3 = fill('{brand}: Call 312-555-0188 or see https://example.com/help today. Reply STOP to opt out.')
        self.assertTrue(campaign.embedded_link)
        self.assertTrue(campaign.embedded_phone)

    def test_the_urls_are_computed_and_frozen_into_the_payload(self):
        brand = self.make_brand(registry_brand_id='B1')
        with self.terms_page():
            campaign = self.make_campaign(brand)
            payload = campaign._registry_payload()
        self.assertEqual(campaign.privacy_policy_url, VALUES['privacy_url'])
        self.assertEqual(campaign.optin_url, '%s/sms-opt-in/%d' % (VALUES['website'], campaign.id))
        self.assertEqual(payload['privacyPolicyLink'], VALUES['privacy_url'])
        self.assertEqual(payload['termsAndConditionsLink'], VALUES['terms_url'])
        self.assertEqual(payload['brandId'], 'B1')
        self.assertEqual(payload['usecase'], 'CUSTOMER_CARE')

    def test_the_use_case_maps_to_a_send_use_case(self):
        brand = self.make_brand()
        campaign = self.make_campaign(brand)
        for use_case, sub, expected in (
                ('MARKETING', '', 'marketing'), ('MIXED', 'CUSTOMER_CARE,MARKETING', 'mixed'),
                ('MIXED', 'CUSTOMER_CARE,ACCOUNT_NOTIFICATION', 'transactional'),
                ('CUSTOMER_CARE', '', 'transactional'), ('2FA', '', 'transactional')):
            campaign.write({'use_case': use_case, 'sub_use_cases': sub})
            self.assertEqual(campaign._send_use_case(), expected, (use_case, sub))

    def test_project_campaign_is_called_with_the_mapped_use_case_on_approval(self):
        textable = FakeAdapter()
        brand = self.make_brand()
        with self.adapters(textable=textable):
            campaign = self.make_campaign(brand, carrier='textable')
            campaign.write({'use_case': 'MIXED', 'sub_use_cases': 'CUSTOMER_CARE,MARKETING'})
            self.make_request(
                carrier='textable', action='attach', campaign_id=campaign.id, brand_id=brand.id, e164=E164,
                state='done', done_at='2026-11-17 12:00:00')
            self.assertEqual(textable.calls_of('project_campaign'), [])
            campaign.write({'registry_state': 'approved', 'registry_campaign_id': 'C9'})
            calls = textable.calls_of('project_campaign')
            self.assertEqual(len(calls), 1)
            company_id, e164, values = calls[0]
            self.assertEqual((company_id, e164), (self.company.id, E164))
            self.assertEqual(values['campaign_state'], 'approved')
            self.assertEqual(values['campaign_reference'], 'C9')
            self.assertEqual(values['campaign_use_case'], 'mixed')
            self.assertEqual(values['help_reply'], campaign.help_message)
            self.assertEqual(values['stop_confirmation'], campaign.optout_message)

            campaign.write({'help_message': fill('{brand}: Call {support_phone} for help. Reply STOP to cancel.')})
            self.assertEqual(len(textable.calls_of('project_campaign')), 2)
            self.assertIn('Call', textable.calls_of('project_campaign')[1][2]['help_reply'])

    def test_the_projection_reaches_only_textable_numbers_and_a_refusal_is_reported(self):
        textable = FakeAdapter(project_campaign=result(ok=False, detail='No such number.'))
        brand = self.make_brand()
        with self.adapters(textable=textable):
            campaign = self.make_campaign(brand, carrier='textable')
            for carrier, e164 in (('textable', E164), ('voicetel', '+13125550188')):
                self.make_request(
                    carrier=carrier, action='attach', campaign_id=campaign.id, brand_id=brand.id, e164=e164,
                    state='done')
            campaign.write({'registry_state': 'approved', 'registry_campaign_id': 'C9'})
        self.assertEqual([call[1] for call in textable.calls_of('project_campaign')], [E164])
        activities = campaign.sudo().activity_ids
        self.assertIn(self.manager, activities.user_id)
        self.assertEqual(len(activities), len(activities.user_id))
        self.assertIn('No such number.', activities[0].note)

    def test_a_detach_clears_the_projection(self):
        textable = FakeAdapter()
        brand = self.make_brand()
        with self.adapters(textable=textable):
            campaign = self.make_campaign(brand, carrier='textable')
            detach = self.make_request(
                carrier='textable', action='detach', campaign_id=campaign.id, brand_id=brand.id, e164=E164,
                state='done')
            detach._after_done()
        values = textable.calls_of('project_campaign')[-1][2]
        self.assertEqual(values['campaign_state'], 'not_approved')
        self.assertEqual((values['help_reply'], values['stop_confirmation']), ('', ''))

    def test_a_registered_campaign_keeps_its_use_case(self):
        from odoo.exceptions import UserError
        campaign = self.make_campaign(self.make_brand())
        campaign.write({'registry_campaign_id': 'C1'})
        with self.assertRaises(UserError):
            campaign.write({'use_case': 'MARKETING'})

    def test_the_opt_in_page_fixture_is_one_form(self):
        self.assertEqual(OPTIN_HTML.count('<form'), 1)
