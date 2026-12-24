"""Call review opens existing evidence under the reader's record access."""
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestCallReview(TransactionCase):
    def setUp(self):
        super().setUp()
        self.reader = new_test_user(self.env, login='caller_review_reader',
                                    groups='base.group_user,connect.group_user')
        self.reputation = self.env['connect.caller.reputation'].create({'e164': '+12025550147'})
        self.call = self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'completed', 'caller': '+12025550147',
            'called': '+12025550148', 'caller_user': self.reader.id,
            'caller_verdict': 'unknown', 'caller_risk_score': 0.0,
            'caller_reputation_id': self.reputation.id,
        }).with_user(self.reader)

    def test_reputation_button_opens_exact_existing_record_without_mutating_assessment(self):
        self.assertTrue(self.call.can_open_caller_reputation)
        before = self.call.read(['caller_verdict', 'caller_risk_score', 'write_date'])
        reputation_before = self.reputation.write_date
        action = self.call.action_open_caller_reputation()
        self.assertEqual(action['res_model'], 'connect.caller.reputation')
        self.assertEqual(action['res_id'], self.reputation.id)
        self.assertEqual(action['view_mode'], 'form')
        self.assertEqual(self.call.read(['caller_verdict', 'caller_risk_score', 'write_date']), before)
        self.assertEqual(self.reputation.write_date, reputation_before)
        self.assertEqual(self.call.caller_verdict, 'unknown')  # zero risk never rewrites Unknown to Safe

    def test_missing_reputation_hides_link_and_refuses_empty_navigation(self):
        self.call.sudo().write({'caller_reputation_id': False})
        self.assertFalse(self.call.can_open_caller_reputation)
        with self.assertRaises(UserError):
            self.call.action_open_caller_reputation()

    def test_reputation_record_rule_hides_link_and_is_rechecked_at_click(self):
        self.assertTrue(self.call.can_open_caller_reputation)
        self.env['ir.rule'].create({
            'name': 'Caller review evidence denial fixture',
            'model_id': self.env['ir.model']._get_id('connect.caller.reputation'),
            'domain_force': repr([('id', '!=', self.reputation.id)]),
        })
        self.call.invalidate_recordset(['can_open_caller_reputation'])
        self.assertTrue(self.call.has_access('read'))
        self.assertFalse(self.call.can_open_caller_reputation)
        with self.assertRaises(AccessError):
            self.call.action_open_caller_reputation()

    def test_effective_call_form_keeps_diagnostics_in_debug_and_media_first(self):
        arch = self.env.ref('connect.view_connect_call_form')._get_combined_arch()
        page, = arch.xpath("//page[@name='recording']")
        self.assertEqual(page, arch.xpath('//notebook/page')[0])
        self.assertTrue(page.xpath("./field[@name='transcript']"))
        summary, = arch.xpath("//group[@name='caller_review_summary']")
        self.assertTrue(summary.xpath(".//field[@name='caller_verdict']"))
        self.assertFalse(summary.xpath(".//field[@name='caller_risk_score']"))
        for name in ('caller_risk_score', 'caller_attestation', 'caller_reputation_id',
                     'caller_calling_from', 'caller_region_reported', 'caller_line_type', 'caller_signal_ids'):
            for node in arch.xpath("//field[@name='%s']" % name):
                # Fields needed only for modifiers may remain invisible inputs.
                if node.get('invisible') == '1':
                    continue
                self.assertTrue(any('base.group_no_one' in ancestor.get('groups', '').split(',')
                                    for ancestor in [node, *node.iterancestors()]), name)
        button, = arch.xpath("//div[@name='button_box']/button[@name='action_open_caller_reputation']")
        self.assertEqual(button.get('invisible'), 'not can_open_caller_reputation')
