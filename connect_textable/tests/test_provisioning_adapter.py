"""The Textable provisioning adapter: landing and assigning the numbers an
operator recorded, and projecting a registered campaign onto a number and its
policy without a second writer. The adapter makes no request."""
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, new_test_user, tagged

from .common import SENDER_A, SENDER_B, SENDER_C, TextableFixtureMixin

PROJECTION = {'connect_sms_campaign_projection': True}
HELP = 'Acme Dental: appointment texts. Reply STOP to opt out. Call 312-555-0123 for help.'
STOP = 'Acme Dental: you are unsubscribed and will receive no more messages.'
RESULT_KEYS = {
    'ok', 'state', 'carrier_ref', 'carrier_status', 'price', 'currency', 'price_stated_by',
    'detail', 'data', 'error_code', 'retryable', 'final'}


@tagged('post_install', '-at_install')
class TestProvisioningAdapter(TextableFixtureMixin, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._textable_fixtures()
        cls.adapter = cls.env['connect.textable.provisioning']
        cls.company_id = cls.number_a.company_id.id
        cls.Policy = cls.env['connect.sms.policy']
        cls.plain_user = new_test_user(
            cls.env, login='provisioning-plain-%s' % cls.run_tag,
            groups='base.group_user,connect.group_user')
        cls.new_number = cls._number(
            'Charlie line', SENDER_C, 'tx-user-charlie', False, False,
            approved=False, assigned=False)
        cls.system_admin = new_test_user(
            cls.env, login='provisioning-system-%s' % cls.run_tag,
            groups='base.group_user,base.group_system')
        cls.stranger = new_test_user(
            cls.env, login='provisioning-stranger-%s' % cls.run_tag, groups='base.group_user')
        cls.other_user = new_test_user(
            cls.env, login='provisioning-other-%s' % cls.run_tag,
            groups='base.group_user,connect.group_user')

    def _values(self, **extra):
        return dict({
            'campaign_state': 'approved', 'campaign_reference': 'C-REG-001',
            'campaign_use_case': 'marketing', 'help_reply': HELP, 'stop_confirmation': STOP,
        }, **extra)

    def _project(self, number=None, **extra):
        number = number or self.number_a
        return self.adapter.project_campaign(self.company_id, number.phone_number, self._values(**extra))

    def _policy(self, number):
        return self.Policy.search([('number_id', '=', number.id)])

    # ------------------------------------------------------------------
    # capabilities
    # ------------------------------------------------------------------

    def test_capabilities_name_a_manual_carrier_with_nothing_to_call(self):
        caps = self.adapter.capabilities(self.company_id)
        self.assertTrue(caps['manual'])
        self.assertTrue(caps['ready'])
        for name in ('search', 'preview', 'order', 'release', 'brand', 'campaign', 'attach',
                     'status', 'extension'):
            self.assertFalse(caps[name], name)
        self.assertEqual(caps['idempotent_actions'], [])

    # ------------------------------------------------------------------
    # land, assign, unassign
    # ------------------------------------------------------------------

    def test_land_finds_the_recorded_number_however_it_is_typed(self):
        for typed in (SENDER_A, '(201) 555-0123', '201-555-0123'):
            result = self.adapter.land(self.company_id, typed)
            self.assertTrue(result['ok'], typed)
            self.assertEqual(set(result), RESULT_KEYS)
            self.assertTrue(result['final'])
            self.assertEqual(result['data'], {
                'res_model': 'connect.textable.number', 'res_id': self.number_a.id,
                'e164': SENDER_A})

    def test_land_does_not_find_a_number_nobody_recorded(self):
        for e164 in ('+13125550999', False):
            result = self.adapter.land(self.company_id, e164)
            self.assertFalse(result['ok'])
            self.assertEqual(result['error_code'], 'number_not_found')
            self.assertEqual(result['data'], {})

    def test_land_looks_only_in_the_named_company(self):
        other = self.env['res.company'].create({'name': 'Other company %s' % self.run_tag})
        self.assertFalse(self.adapter.land(other.id, SENDER_A)['ok'])
        self.assertFalse(self.adapter.land(0, SENDER_A)['ok'])

    def test_assign_links_the_connect_user_and_keeps_the_others(self):
        other = self._connect_user(self.other_user)
        result = self.adapter.assign(
            self.company_id, SENDER_C, 'direct', self.other_user.id, False, False)
        self.assertTrue(result['ok'], result['detail'])
        self.assertEqual(
            result['data'], {'res_model': 'connect.textable.number', 'res_id': self.new_number.id})
        self.assertEqual(self.new_number.user_ids, other)
        self.adapter.assign(self.company_id, SENDER_C, 'direct', self.sender_user.id, False, False)
        self.assertEqual(self.new_number.user_ids, other | self.connect_user)
        again = self.adapter.assign(
            self.company_id, SENDER_C, 'direct', self.sender_user.id, False, False)
        self.assertTrue(again['ok'])
        self.assertEqual(self.new_number.user_ids, other | self.connect_user)

    def test_assign_says_when_the_person_sends_through_another_provider(self):
        user = new_test_user(
            self.env, login='provisioning-twilio-%s' % self.run_tag,
            groups='base.group_user,connect.group_user')
        connect_user = self._connect_user(user, provider=False)
        self.assertNotEqual(connect_user.message_provider, 'textable')
        result = self.adapter.assign(self.company_id, SENDER_C, 'direct', user.id, False, False)
        self.assertTrue(result['ok'])
        self.assertIn('message provider', result['detail'])

    def test_an_agent_cannot_be_assigned_to_text(self):
        result = self.adapter.assign(self.company_id, SENDER_C, 'direct', False, True, False)
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_code'], 'agent_unsupported')
        self.assertFalse(self.new_number.user_ids)

    def test_assign_refuses_an_extension_a_missing_number_and_a_stranger(self):
        extension = self.adapter.assign(
            self.company_id, SENDER_C, 'extension', self.sender_user.id, False, '101')
        self.assertEqual(extension['error_code'], 'extension_unsupported')
        missing = self.adapter.assign(
            self.company_id, '+13125550999', 'direct', self.sender_user.id, False, False)
        self.assertEqual(missing['error_code'], 'number_not_found')
        stranger = self.adapter.assign(
            self.company_id, SENDER_C, 'direct', self.stranger.id, False, False)
        self.assertEqual(stranger['error_code'], 'connect_user_missing')
        self.assertEqual(stranger['detail'], 'Add this person to Connect first.')
        self.assertFalse(self.new_number.user_ids)

    def test_unassign_takes_everyone_off_the_number(self):
        self.assertTrue(self.number_b.user_ids)
        result = self.adapter.unassign(self.company_id, SENDER_B)
        self.assertTrue(result['ok'])
        self.assertFalse(self.number_b.user_ids)
        self.assertEqual(self.adapter.unassign(self.company_id, '+13125550999')['error_code'],
                         'number_not_found')

    def test_a_system_administrator_reaches_the_adapter(self):
        adapter = self.adapter.with_user(self.system_admin)
        self.assertTrue(adapter.land(self.company_id, SENDER_A)['ok'])
        result = adapter.project_campaign(self.company_id, SENDER_A, self._values())
        self.assertTrue(result['ok'], result['detail'])
        self.assertTrue(self.number_a.campaign_projected)
        self.assertEqual(self._policy(self.number_a).help_reply, HELP)

    def test_only_the_system_reaches_the_adapter(self):
        adapter = self.adapter.with_user(self.plain_user)
        users_before = self.number_a.user_ids
        for result in (
                adapter.land(self.company_id, SENDER_A),
                adapter.assign(self.company_id, SENDER_A, 'direct', self.other_user.id, False, False),
                adapter.unassign(self.company_id, SENDER_A),
                adapter.project_campaign(self.company_id, SENDER_A, self._values())):
            self.assertFalse(result['ok'])
            self.assertEqual(result['error_code'], 'not_authorised')
        self.assertEqual(self.number_a.user_ids, users_before)
        self.assertFalse(self.number_a.campaign_projected)
        self.assertFalse(self._policy(self.number_a))

    # ------------------------------------------------------------------
    # the campaign projection
    # ------------------------------------------------------------------

    def test_project_campaign_writes_the_number_and_the_policy_texts(self):
        self.assertEqual(self.number_a.campaign_use_case, 'transactional')
        result = self._project()
        self.assertTrue(result['ok'], result['detail'])
        self.assertEqual(set(result), RESULT_KEYS)
        number = self.number_a
        self.assertEqual(
            (number.campaign_state, number.campaign_reference, number.campaign_use_case),
            ('approved', 'C-REG-001', 'marketing'))
        self.assertTrue(number.campaign_projected)
        policy = self._policy(number)
        self.assertEqual(len(policy), 1)
        self.assertEqual((policy.help_reply, policy.stop_confirmation), (HELP, STOP))
        self.assertEqual(policy.projected_campaign_reference, 'C-REG-001')
        self.assertEqual(result['data']['policy_id'], policy.id)

    def test_projecting_again_updates_the_same_policy_row(self):
        self._project()
        policy = self._policy(self.number_a)
        self._project(help_reply='Call us on 312-555-0123. Reply STOP to opt out.')
        self.assertEqual(self._policy(self.number_a), policy)
        self.assertEqual(policy.help_reply, 'Call us on 312-555-0123. Reply STOP to opt out.')

    def test_a_direct_write_of_a_projected_text_is_refused(self):
        self._project()
        policy = self._policy(self.number_a)
        for vals in ({'help_reply': 'Changed'}, {'stop_confirmation': 'Changed'},
                     {'projected_campaign_reference': False}):
            with self.assertRaises(UserError, msg=str(vals)):
                policy.write(vals)
        self.assertEqual((policy.help_reply, policy.stop_confirmation), (HELP, STOP))
        self.assertEqual(policy.projected_campaign_reference, 'C-REG-001')
        policy.with_context(**PROJECTION).write({'help_reply': 'Changed by the projection'})
        self.assertEqual(policy.help_reply, 'Changed by the projection')

    def test_the_projection_context_means_nothing_without_the_superuser(self):
        self._project()
        policy = self._policy(self.number_a)
        number = self.number_a
        admin = self.system_admin
        for vals in ({'help_reply': 'Changed by a client'}, {'projected_campaign_reference': False}):
            with self.assertRaises(UserError, msg=str(vals)):
                policy.with_user(admin).with_context(**PROJECTION).write(vals)
        with self.assertRaises(UserError):
            number.with_user(admin).with_context(**PROJECTION).write({'campaign_projected': False})
        self.assertEqual(policy.help_reply, HELP)
        self.assertEqual(policy.projected_campaign_reference, 'C-REG-001')
        self.assertTrue(number.campaign_projected)

    def test_a_projected_policy_cannot_be_deleted_or_moved_to_another_number(self):
        self._project()
        policy = self._policy(self.number_a)
        with self.assertRaises(UserError):
            policy.write({'number_id': self.number_b.id})
        with self.assertRaises(UserError):
            policy.unlink()
        with self.assertRaises(UserError):
            policy.with_user(self.system_admin).with_context(**PROJECTION).unlink()
        self.assertEqual(policy.number_id, self.number_a)
        self.assertTrue(policy.exists())
        policy.with_context(**PROJECTION).unlink()
        self.assertFalse(policy.exists())

    def test_a_policy_that_was_never_projected_stays_editable(self):
        policy = self.Policy.create({'number_id': self.number_b.id})
        policy.write({'help_reply': HELP, 'stop_confirmation': STOP, 'keyword_replies': True})
        self.assertEqual(policy.help_reply, HELP)
        self.assertFalse(policy.projected_campaign_reference)
        with self.assertRaises(UserError):
            self.Policy.create({'number_id': self.number_a.id, 'help_reply': HELP,
                                'projected_campaign_reference': 'C-FORGED'})

    def test_a_direct_write_of_a_projected_campaign_field_is_refused(self):
        self._project()
        number = self.number_a
        for vals in ({'campaign_state': 'not_approved'}, {'campaign_reference': 'C-OTHER'},
                     {'campaign_use_case': 'mixed'}, {'campaign_projected': False}):
            with self.assertRaises(UserError, msg=str(vals)):
                number.write(vals)
        self.assertEqual(
            (number.campaign_state, number.campaign_reference, number.campaign_use_case),
            ('approved', 'C-REG-001', 'marketing'))
        self.assertTrue(number.campaign_projected)
        number.with_context(**PROJECTION).write({'campaign_use_case': 'mixed'})
        self.assertEqual(number.campaign_use_case, 'mixed')
        number.write({'name': 'Renamed line', 'hourly_cap': 12})
        self.assertEqual(number.name, 'Renamed line')

    def test_a_number_that_was_never_projected_keeps_its_operator(self):
        self.number_b.write({'campaign_use_case': 'mixed', 'campaign_reference': 'CAMP-HAND'})
        self.assertEqual(self.number_b.campaign_use_case, 'mixed')
        self.assertFalse(self.number_b.campaign_projected)
        with self.assertRaises(UserError):
            self.number_b.write({'campaign_projected': True})

    def test_keyword_replies_are_never_switched_by_a_projection(self):
        self._project()
        policy = self._policy(self.number_a)
        self.assertFalse(policy.keyword_replies)
        policy.keyword_replies = True
        self._project(help_reply='Call 312-555-0123.')
        self.assertTrue(policy.keyword_replies)
        self.assertEqual(self._policy(self.number_a).keyword_replies, True)
        self._project(campaign_state='not_approved', help_reply='', stop_confirmation='')
        self.assertTrue(policy.keyword_replies)

    def test_detaching_clears_the_texts_and_holds_the_number(self):
        self._project()
        result = self._project(
            campaign_state='not_approved', help_reply='', stop_confirmation='')
        self.assertTrue(result['ok'])
        number = self.number_a
        policy = self._policy(number)
        self.assertEqual(number.campaign_state, 'not_approved')
        self.assertFalse(policy.help_reply)
        self.assertFalse(policy.stop_confirmation)
        self.assertEqual(policy.projected_campaign_reference, 'C-REG-001')
        self.assertTrue(number.campaign_projected)

    def test_a_campaign_without_a_registry_id_marks_the_row_pending_registration(self):
        self._project(campaign_state='not_approved', campaign_reference='',
                      help_reply='', stop_confirmation='')
        policy = self._policy(self.number_a)
        self.assertEqual(policy.projected_campaign_reference, 'pending registration')
        self.assertFalse(self.number_a.campaign_reference)
        self.assertEqual(self.number_a.campaign_state, 'not_approved')
        self.assertTrue(self.number_a.campaign_projected)
        with self.assertRaises(UserError):
            policy.write({'help_reply': 'Changed'})

    def test_an_approved_campaign_without_a_reference_changes_nothing(self):
        result = self._project(number=self.number_b, campaign_reference='')
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_code'], 'invalid_projection')
        self.assertIn('campaign reference', result['detail'])
        number = self.number_b
        self.assertFalse(number.campaign_projected)
        self.assertEqual(number.campaign_reference, 'CAMP-BRAVO')
        self.assertFalse(self._policy(number))

    def test_a_text_the_policy_refuses_changes_nothing(self):
        result = self._project(number=self.number_b, help_reply='x' * 1601)
        self.assertFalse(result['ok'])
        self.assertIn('1600', result['detail'])
        self.assertFalse(self.number_b.campaign_projected)
        self.assertEqual(self.number_b.campaign_use_case, 'transactional')
        self.assertFalse(self._policy(self.number_b))

    def test_an_unknown_state_or_use_case_is_refused(self):
        for extra in ({'campaign_state': 'pending'}, {'campaign_use_case': 'unset'},
                      {'campaign_use_case': 'political'}):
            result = self._project(**extra)
            self.assertEqual(result['error_code'], 'invalid_projection', extra)
        self.assertFalse(self.number_a.campaign_projected)

    def test_projecting_to_a_number_nobody_recorded_is_refused(self):
        result = self.adapter.project_campaign(self.company_id, '+13125550999', self._values())
        self.assertEqual(result['error_code'], 'number_not_found')
