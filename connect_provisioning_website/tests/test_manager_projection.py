"""A provisioning manager who is not a system administrator edits the texts of an approved
campaign, and the numbers attached to it follow."""
from odoo.tests import tagged

from odoo.addons.connect_provisioning.tests.common import E164

from .test_pages import OptinCase

NEW_HELP = 'Acme Dental: appointment texts. Reply STOP to opt out. Call 312-555-0123 for help.'
NEW_STOP = 'Acme Dental: you are unsubscribed and will receive no more messages.'


@tagged('post_install', '-at_install')
class TestManagerProjection(OptinCase):

    def setUp(self):
        super().setUp()
        self.number = self.attach_numbers(E164)
        # Approval projects the campaign onto its attached number.
        self.campaign.write({'registry_state': 'approved', 'registry_campaign_id': 'C-REG-001'})
        self.policy = self.env['connect.sms.policy'].search([('number_id', '=', self.number.id)])

    def _manager_activities(self):
        return self.campaign.sudo().activity_ids.filtered(
            lambda a: a.summary.startswith('The texting setup'))

    def test_a_managers_text_edit_reaches_the_number_policy(self):
        self.assertFalse(self.manager.has_group('base.group_system'))
        self.assertEqual(self.policy.help_reply, self.campaign.help_message)
        self.campaign.with_user(self.manager).write({
            'help_message': NEW_HELP, 'optout_message': NEW_STOP})
        self.assertEqual((self.policy.help_reply, self.policy.stop_confirmation), (NEW_HELP, NEW_STOP))
        self.assertEqual(self.policy.projected_campaign_reference, 'C-REG-001')
        self.assertTrue(self.number.campaign_projected)
        self.assertEqual(self.number.campaign_reference, 'C-REG-001')
        self.assertFalse(self._manager_activities())

    def test_a_text_edit_by_a_person_who_is_not_a_manager_leaves_the_policy_and_tells_the_managers(self):
        before = self.policy.help_reply
        self.assertNotEqual(before, NEW_HELP)
        self.campaign.with_user(self.user).write({'help_message': NEW_HELP})
        self.assertEqual(self.policy.help_reply, before)
        self.assertTrue(self._manager_activities())
