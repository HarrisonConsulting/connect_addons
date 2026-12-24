from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import E164, FakeAdapter, ProvisioningCase, result


@tagged('post_install', '-at_install')
class TestNumberWizard(ProvisioningCase):

    def _wizard(self, **values):
        return self.env['connect.provisioning.number.wizard'].with_user(self.user).create(values)

    def test_the_defaults_come_from_the_company(self):
        with self.adapters(voicetel=FakeAdapter()):
            wizard = self._wizard()
        self.assertEqual(wizard.area_code, '312')
        self.assertEqual(wizard.starts_with, '1312')
        self.assertEqual(wizard.state_code, 'IL')
        self.assertEqual(wizard.quantity, 10)
        self.assertEqual(wizard.carrier, 'voicetel')
        self.assertEqual(wizard.step, '1')

    def test_the_only_ready_carrier_is_the_default(self):
        ready = FakeAdapter(capabilities={'ready': True})
        not_ready = FakeAdapter(capabilities={'ready': False, 'not_ready_reason': 'No key.'})
        with self.adapters(voicetel=not_ready, apidaze=ready):
            self.assertEqual(self._wizard().carrier, 'apidaze')
        with self.adapters(voicetel=not_ready):
            wizard = self._wizard()
            self.assertEqual(wizard.carrier, 'voicetel')
            self.assertEqual(wizard.carrier_not_ready, 'No key.')

    def test_search_is_called_only_when_the_button_is_pressed(self):
        fake = FakeAdapter()
        with self.adapters(voicetel=fake):
            wizard = self._wizard(assignee_user_id=self.user.id)
            wizard.action_next()
            self.assertEqual(wizard.step, '2')
            self.assertEqual(fake.calls_of('search'), [])
            wizard.action_search()
            self.assertEqual(fake.calls_of('search'), [(self.company.id, '312', 10)])
            self.assertEqual(wizard.line_ids.mapped('e164'), [E164])
            self.assertFalse(wizard.picked_e164)
            wizard.line_ids.action_pick()
            self.assertEqual(wizard.picked_e164, E164)
            self.assertTrue(wizard.line_ids.picked)

    def test_a_search_needs_a_three_digit_area_code(self):
        fake = FakeAdapter()
        with self.adapters(voicetel=fake):
            wizard = self._wizard(area_code='31')
            with self.assertRaises(UserError):
                wizard.action_search()
        self.assertEqual(fake.calls_of('search'), [])

    def test_a_voicetel_number_must_be_picked(self):
        with self.adapters(voicetel=FakeAdapter()):
            wizard = self._wizard(assignee_user_id=self.user.id)
            wizard.action_next()
            with self.assertRaises(UserError):
                wizard.action_next()

    def test_picking_makes_the_order_and_assign_steps(self):
        fake = FakeAdapter()
        with self.adapters(voicetel=fake):
            wizard = self._wizard(assignee_user_id=self.user.id)
            wizard.action_next()
            wizard.action_search()
            wizard.line_ids.action_pick()
            wizard.action_next()
            self.assertEqual(wizard.step, '4')
            root = wizard.root_id
            self.assertEqual(root.action, 'order')
            self.assertEqual(root.payload_frozen, {'numbers': [E164], 'route': 'voiceml'})
            self.assertEqual(root.step_ids.mapped('action'), ['assign'])
            self.assertEqual(set(root._plan().mapped('state')), {'review'})
            self.assertEqual(root.step_ids.payload_frozen['user_id'], self.user.id)
            self.assertEqual(len(fake.calls_of('search')), 1)
            self.assertEqual(len(fake.calls_of('execute')), 0)

    def test_a_texting_number_adds_an_attach_step(self):
        brand = self.make_brand()
        with self.adapters(voicetel=FakeAdapter()):
            campaign = self.make_campaign(brand, carrier='voicetel')
            campaign.write({'registry_state': 'in_review', 'registry_campaign_id': 'C1'})
            wizard = self._wizard(assignee_user_id=self.user.id, use='both', picked_e164=E164)
            with self.assertRaises(UserError):
                wizard.write({'step': '3'})
                wizard.action_next()
            wizard.write({'campaign_id': campaign.id, 'step': '2'})
            wizard.action_next()
            self.assertEqual(wizard.step, '3')
            wizard.action_next()
            steps = wizard.root_id.step_ids.sorted('sequence')
            self.assertEqual(steps.mapped('action'), ['assign', 'attach'])
            self.assertEqual(steps[1].campaign_id, campaign)

    def test_the_number_ordered_by_the_wizard_is_attached_to_the_campaign(self):
        """The later steps take the ordered number, so the campaign lists it once the attach is done."""
        brand = self.make_brand()
        fake = FakeAdapter()
        with self.adapters(voicetel=fake):
            campaign = self.make_campaign(brand, carrier='voicetel')
            campaign.write({'registry_state': 'approved', 'registry_campaign_id': 'C1'})
            wizard = self._wizard(
                assignee_user_id=self.user.id, use='both', picked_e164=E164, price_estimate=2.0,
                campaign_id=campaign.id, step='2')
            wizard.action_next()
            wizard.action_next()
            root = wizard.root_id
            attach = root.step_ids.filtered(lambda step: step.action == 'attach')
            self.assertFalse(attach.e164)
            self.confirm(root)
            self.run_submit()
            self.assertEqual(set(root._plan().mapped('state')), {'done'})
            self.assertEqual(attach.e164, E164)
            self.assertEqual(campaign._attached_e164s(), [E164])
            self.assertEqual(campaign.number_e164s, E164)

    def test_a_wizard_does_not_edit_a_plan_that_is_not_its_users(self):
        with self.adapters(voicetel=FakeAdapter()):
            other = self.make_order()
            other.action_review()
            wizard = self._wizard(assignee_user_id=self.user.id, root_id=other.id)
            with self.assertRaises(AccessError):
                wizard.action_recheck()
        self.assertEqual(other.state, 'review')

    def test_apidaze_says_there_is_no_preview(self):
        notes = 'Picks the first available number. There is no preview.'
        fake = FakeAdapter(capabilities={'search': False, 'preview': False, 'extension': False, 'notes': notes})
        with self.adapters(apidaze=fake):
            wizard = self._wizard(assignee_user_id=self.user.id)
            self.assertEqual(wizard.carrier, 'apidaze')
            self.assertEqual(wizard.carrier_note, notes)
            with self.assertRaises(UserError):
                wizard.action_search()
            wizard.write({'step': '2'})
            wizard.action_next()
            self.assertEqual(wizard.root_id.payload_frozen, {'state': 'IL', 'starts_with': '1312'})
        self.assertEqual(fake.calls_of('search'), [])
        arch = self.env.ref('connect_provisioning.view_provisioning_number_wizard_form').arch_db
        self.assertIn('There is no preview', arch)
        self.assertIn('first available number', arch)

    def test_an_extension_needs_a_carrier_that_gives_one(self):
        with self.adapters(apidaze=FakeAdapter(capabilities={'extension': False})):
            wizard = self._wizard(assignee_user_id=self.user.id, line_kind='extension')
            with self.assertRaises(UserError):
                wizard.action_next()

    def test_an_agent_cannot_take_a_text_only_line(self):
        with self.adapters(voicetel=FakeAdapter()):
            wizard = self._wizard(assignee_kind='agent', use='text')
            with self.assertRaises(UserError):
                wizard.action_next()

    def test_textable_asks_the_provider_through_a_packet(self):
        """The provider assigns the number: a packet, the operator's result, then the line is assigned."""
        textable = FakeAdapter(capabilities={'search': False, 'attach': False, 'manual': True, 'extension': False})
        with self.adapters(textable=textable):
            wizard = self._wizard(assignee_user_id=self.user.id, carrier='textable')
            wizard.write({'step': '2'})
            wizard.action_next()
            root = wizard.root_id
            self.assertEqual((root.action, root.carrier), ('packet', 'textable'))
            self.assertEqual(root.payload_frozen['kind'], 'number')
            self.assertEqual(root.step_ids.mapped('action'), ['assign'])
            self.confirm(root)
            self.run_submit()
            self.assertEqual(root.state, 'waiting')
            self.assertEqual(self.Request._cron_poll(), None)
            self.assertEqual(textable.calls_of('status'), [])
            self.env['connect.provisioning.manual.result.wizard'].with_user(self.manager).create({
                'request_id': root.id, 'e164': '(312) 555-0199'}).action_record()
            self.assertEqual((root.state, root.e164), ('done', E164))
            self.run_submit()
            self.assertEqual(root.step_ids.state, 'done')
            self.assertEqual(textable.calls_of('assign')[0][1], E164)
