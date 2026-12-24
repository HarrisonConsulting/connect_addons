import json

from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import FakeAdapter, ProvisioningCase


@tagged('post_install', '-at_install')
class TestRegistrationWizard(ProvisioningCase):

    def _wizard(self, route):
        """A wizard walked to the Review step for one route, with the brand and campaign saved as it went."""
        Wizard = self.env['connect.provisioning.registration.wizard'].with_user(self.user)
        wizard = Wizard.create({})
        values = {'vertical': 'PROFESSIONAL', 'attest_legal_name': True, 'attest_actual_sender': True,
                  'registration_route': route, 'price_estimate': 5.0}
        if route == 'voicetel_csp':
            values['attest_csp_of_record'] = True
        wizard.write(values)
        wizard.brand_id.sudo().registry_state = 'draft'
        for _step in range(4):
            wizard.action_next()
        return wizard

    def test_the_brand_is_prefilled_and_saved_as_you_go(self):
        with self.adapters(voicetel=FakeAdapter()):
            wizard = self.env['connect.provisioning.registration.wizard'].with_user(self.user).create({})
        self.assertEqual(wizard.company_name, self.company.name)
        self.assertEqual(wizard.ein, '12-3456789')
        self.assertEqual(wizard.phone, '+13125550123')
        self.assertEqual(wizard.registration_route, 'voicetel_csp')
        self.assertTrue(wizard.brand_id.id)
        self.assertFalse(wizard.campaign_id)
        with self.assertRaises(UserError):
            wizard.action_next()
        wizard.vertical = 'PROFESSIONAL'
        wizard.action_next()
        self.assertEqual(wizard.step, '2')
        self.assertEqual(wizard.campaign_id.brand_id, wizard.brand_id)
        self.assertEqual(wizard.brand_id.vertical, 'PROFESSIONAL')

    def test_a_template_fills_the_texts_once(self):
        with self.pages(self.site_pages()), self.terms_page():
            wizard = self.env['connect.provisioning.registration.wizard'].with_user(self.user).create({})
            wizard.vertical = 'PROFESSIONAL'
            wizard.action_next()
            wizard.template_id = self.env.ref('connect_provisioning.campaign_template_delivery_notification')
            wizard.action_next()
            campaign = wizard.campaign_id
            self.assertEqual(campaign.use_case, 'DELIVERY_NOTIFICATION')
            self.assertIn(self.company.name, campaign.sample_1)
            self.assertIn(campaign.optin_url, campaign.message_flow)
            wizard.sample_1 = 'Edited: %s reply STOP to opt out.' % self.company.name
            wizard.action_back()
            wizard.action_next()
        self.assertTrue(campaign.sample_1.startswith('Edited:'))

    def test_the_portal_route_is_one_packet_step(self):
        with self.pages(self.site_pages()), self.terms_page():
            wizard = self._wizard('provider_portal')
            root = wizard.root_id
            self.assertEqual(wizard.step, '5')
            self.assertEqual((root.action, root.carrier, root.state), ('packet', 'textable', 'review'))
            self.assertFalse(root.step_ids)
            attachments = self.env['ir.attachment'].search([('res_model', '=', root._name), ('res_id', '=', root.id)])
            self.assertEqual(sorted(attachments.mapped('mimetype')), ['application/json', 'application/pdf'])
            packet = attachments.filtered(lambda a: a.mimetype == 'application/pdf')
            self.assertEqual(packet.name, '%s packet.pdf' % root.name)
            self.assertEqual((packet.res_model, packet.res_id), (root._name, root.id))
            data = json.loads(attachments.filtered(lambda a: a.mimetype == 'application/json').raw)
            self.assertEqual(data['brand']['ein'], '12-3456789')
            self.assertEqual(data['campaign']['usecase'], 'CUSTOMER_CARE')
            self.assertEqual(root.payload_frozen['attachment_id'], packet.id)

    def test_the_voicetel_route_is_four_regulator_steps(self):
        with self.adapters(voicetel=FakeAdapter()), self.pages(self.site_pages()), self.terms_page():
            wizard = self._wizard('voicetel_csp')
            root = wizard.root_id
            steps = root.step_ids.sorted('sequence')
            self.assertEqual([root.action] + steps.mapped('action'),
                             ['brand_submit', 'brand_register', 'campaign_submit', 'campaign_register'])
            self.assertEqual({root.carrier, *steps.mapped('carrier')}, {'voicetel'})
            self.assertEqual(set(root._plan().mapped('state')), {'review'})
            self.assertEqual(steps[1:].campaign_id, wizard.campaign_id)

    def test_a_verified_brand_skips_its_steps(self):
        with self.adapters(voicetel=FakeAdapter()), self.pages(self.site_pages()), self.terms_page():
            wizard = self.env['connect.provisioning.registration.wizard'].with_user(self.user).create({})
            wizard.write({'vertical': 'PROFESSIONAL', 'registration_route': 'voicetel_csp', 'attest_csp_of_record': True})
            wizard.brand_id.sudo().registry_state = 'verified'
            for _step in range(4):
                wizard.action_next()
            root = wizard.root_id
        self.assertEqual([root.action] + root.step_ids.sorted('sequence').mapped('action'),
                         ['campaign_submit', 'campaign_register'])

    def test_the_packet_waits_for_the_portal_and_the_manual_result_closes_it(self):
        with self.pages(self.site_pages()), self.terms_page():
            wizard = self._wizard('provider_portal')
            root = wizard.root_id
            self.confirm(root)
            self.assertEqual(root.state, 'queued')
            self.run_submit()
            campaign, brand = wizard.campaign_id, wizard.brand_id
            self.assertEqual(root.state, 'waiting')
            self.assertEqual(campaign.registry_state, 'packet_sent')
            portal_type = self.env.ref('connect_provisioning.mail_activity_portal_step')
            activities = root.activity_ids.filtered(lambda a: a.activity_type_id == portal_type)
            self.assertTrue(activities)
            self.assertIn(self.manager, activities.user_id)

            manual = self.env['connect.provisioning.manual.result.wizard'].with_user(self.manager).create({
                'request_id': root.id, 'brand_registry_id': 'TCR-B1', 'brand_state': 'vetted_verified',
                'campaign_registry_id': 'TCR-C1', 'campaign_state': 'approved', 'note': 'Approved in the portal.'})
            manual.action_record()
        self.assertEqual(root.state, 'done')
        self.assertEqual((brand.registry_brand_id, brand.registry_state), ('TCR-B1', 'vetted_verified'))
        self.assertEqual((campaign.registry_campaign_id, campaign.registry_state), ('TCR-C1', 'approved'))
        self.assertFalse(root.activity_ids.filtered(lambda a: a.activity_type_id == portal_type))

    def test_a_manual_result_needs_a_state(self):
        with self.pages(self.site_pages()), self.terms_page():
            wizard = self._wizard('provider_portal')
            root = wizard.root_id
            self.confirm(root)
            self.run_submit()
            manual = self.env['connect.provisioning.manual.result.wizard'].with_user(self.manager).create({
                'request_id': root.id})
            with self.assertRaises(UserError):
                manual.action_record()
            self.assertEqual(root.state, 'waiting')

    def test_submit_for_approval_asks_the_managers(self):
        with self.pages(self.site_pages()), self.terms_page():
            wizard = self._wizard('provider_portal')
            wizard.action_submit_for_approval()
        approval = self.env.ref('connect_provisioning.mail_activity_approval')
        activities = wizard.root_id.activity_ids.filtered(lambda a: a.activity_type_id == approval)
        self.assertIn(self.manager, activities.user_id)

    def test_a_block_stops_the_submit(self):
        with self.pages(self.site_pages()), self.terms_page():
            wizard = self._wizard('provider_portal')
            wizard.brand_id.attest_actual_sender = False
            wizard.root_id._recheck_plan()
            with self.assertRaises(UserError):
                wizard.action_submit_for_approval()
