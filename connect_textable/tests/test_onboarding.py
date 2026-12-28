"""Set-up wizard tests. All provider traffic is synthetic."""
import json
from datetime import timedelta
from unittest.mock import patch

import requests

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged

from odoo.addons.connect.tools.contact_contract import ContactRefused

from ..models.relay import RELAY_ROUTE_PREFIX, relay_token_hash
from ..models.settings import public_origin
from .common import (CONTACT, ORG_ID, SENDER_A, TEXTABLE_USER_A, FakeTextable,
                     TextableSendCase, capture_logs, credential_reads, watch_parameter_reads)

DB_ORIGIN = 'https://odoo.example.com'


@tagged('post_install', '-at_install')
class TestTextableOnboarding(TextableSendCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.admin = new_test_user(cls.env, login='onboarding-' + cls.run_tag,
                                  groups='base.group_user,base.group_system')
        params = cls.env['ir.config_parameter'].sudo()
        params.set_param('connect.api_url', DB_ORIGIN)
        params.set_param('web.base.url', 'http://insecure.example.com')

    def _wizard(self):
        action = self.number_a.with_user(self.admin).action_textable_onboarding()
        return self.env['connect.textable.onboarding'].with_user(self.admin).browse(action['res_id'])

    def _relay(self, user=TEXTABLE_USER_A):
        return self.env['connect.textable.relay'].sudo().search([('textable_user_id', '=', user)])

    def _advance(self, wizard, step):
        """Walk forward, creating the relay URL at step 3 and verifying at step 4."""
        while int(wizard.step) < step:
            if wizard.step == '3' and not self._relay().token_hash:
                wizard.action_issue_relay()
            if wizard.step == '4':
                self._verify(wizard)
            action = wizard.action_continue()
            self.assertEqual(action['res_id'], wizard.id)

    def _verify(self, wizard):
        wizard.write({'test_recipient': CONTACT})
        fake = FakeTextable(200)
        with self.enter_registry_test_mode(), fake.installed():
            wizard.action_verify_relay()
        body = json.loads(fake.calls[0].request.body)['message']
        self.assertEqual(self._echo(body, TextableOrganizationID=ORG_ID), 'ok')
        wizard.invalidate_recordset()
        wizard.action_refresh_relay()
        self.assertEqual(wizard.verify_status, 'verified')

    def _echo(self, body, **overrides):
        payload = {
            'MessageID': 'echo-%s-%s' % (self.run_tag, len(body)),
            'ToNumber': CONTACT,
            'FromNumber': SENDER_A,
            'MessageBody': body,
            'MessageDirection': 'out',
            'TextableUserID': TEXTABLE_USER_A,
            'TextableOrganizationID': 'org-learned-%s' % self.run_tag,
            'Media': [],
        }
        payload.update(overrides)
        return self.env['connect.message']._textable_relay(payload, TEXTABLE_USER_A)

    # ------------------------------------------------------------------
    # Form and navigation
    # ------------------------------------------------------------------

    def test_a_new_wizard_form_opens_with_empty_progress(self):
        # The web client's first onchange on a new form evaluates every field's default.
        Wizard = self.env['connect.textable.onboarding'].with_user(self.admin)
        result = Wizard.onchange({}, [], {'evidence': {}, 'summary': {}, 'step': {}, 'relay_origin': {}})
        self.assertFalse(result['value']['evidence'])
        self.assertIn('not done yet', result['value']['summary'])
        self.assertEqual(result['value']['relay_origin'], DB_ORIGIN)

    def test_the_whole_path_sends_one_text_and_closes(self):
        wizard = self._wizard()
        self.assertEqual(wizard.relay_origin, DB_ORIGIN)
        self._advance(wizard, 5)
        self.assertEqual(wizard.step, '5')
        self.assertEqual([wizard.evidence[s]['status'] for s in '1234'],
                         ['done', 'done', 'done', 'verified'])
        self.assertFalse(wizard.relay_url)
        result = wizard.action_finish()
        self.assertEqual(result['type'], 'ir.actions.act_window_close')
        self.assertTrue(wizard.finished)
        for forbidden in (self.uid_a, self.key_a, self.number_a.phone_number, RELAY_ROUTE_PREFIX):
            self.assertNotIn(forbidden, wizard.summary)

    def test_the_contact_gate_kill_switch_holds_the_verification_text(self):
        wizard = self._wizard()
        self._advance(wizard, 4)
        wizard.write({'test_recipient': CONTACT})
        self.env['ir.config_parameter'].sudo().set_param('connect.contact_kill_switch', '1')
        fake = FakeTextable(200)
        with self.assertRaises(ContactRefused), self.enter_registry_test_mode(), fake.installed():
            wizard.action_verify_relay()
        self.assertEqual(fake.calls, [])

    def test_each_step_refuses_to_continue_until_done(self):
        wizard = self.env['connect.textable.onboarding'].with_user(self.admin).create(
            {'company_id': self.env.company.id})
        with self.assertRaises(UserError), self.env.cr.savepoint():
            wizard.action_continue()
        wizard.write({'number_id': self.number_a.id})
        wizard.action_continue()
        wizard.action_continue()
        self.assertEqual(wizard.step, '3')
        with self.assertRaises(UserError), self.env.cr.savepoint():
            wizard.action_continue()
        wizard.action_issue_relay()
        wizard.action_continue()
        self.assertEqual(wizard.step, '4')
        with self.assertRaises(UserError), self.env.cr.savepoint():
            wizard.action_continue()
        self.assertEqual(wizard.step, '4')

    def test_wrong_step_actions_cannot_skip_ahead(self):
        wizard = self._wizard()
        for method in ('action_back', 'action_issue_relay', 'action_verify_relay', 'action_refresh_relay',
                       'action_confirm_organization', 'action_finish'):
            with self.subTest(method=method), self.assertRaises(UserError):
                getattr(wizard, method)()
        self._advance(wizard, 2)
        with self.assertRaises(UserError):
            wizard.action_check_connection()
        self.assertEqual(wizard.step, '2')

    def test_back_clears_the_step_and_later_ones(self):
        wizard = self._wizard()
        self._advance(wizard, 5)
        wizard.action_back()
        self.assertEqual(wizard.step, '4')
        self.assertEqual(set(wizard.evidence), {'1', '2', '3'})
        self.assertFalse(wizard.verify_message_id)
        self.assertEqual(wizard.verify_status, 'idle')
        wizard.write({'intended_account': 'changed'})
        self.assertEqual(wizard.step, '1')
        self.assertFalse(wizard.evidence)

    def test_archived_number_and_missing_tenant_stop_at_step_one(self):
        self.number_a.active = False
        wizard = self._wizard()
        with self.assertRaises(UserError), self.env.cr.savepoint():
            wizard.action_continue()
        self.number_a.active = True
        self.env['connect.settings'].set_param('textable_base_url', False)
        wizard = self._wizard()
        with self.assertRaises(UserError), self.env.cr.savepoint():
            wizard.action_continue()
        self.assertEqual(wizard.step, '1')

    # ------------------------------------------------------------------
    # Step 2: the address is picked, never typed
    # ------------------------------------------------------------------

    def test_public_origin_reads_only_https_hosts(self):
        self.assertEqual(public_origin('www.example.com'), 'https://www.example.com')
        self.assertEqual(public_origin('https://Example.com/odoo?x=1#y'), 'https://example.com')
        self.assertEqual(public_origin('https://example.com:8443/'), 'https://example.com:8443')
        self.assertEqual(public_origin('https://example.com:443'), 'https://example.com')
        for refused in ('http://example.com', 'ftp://example.com', 'https://u:p@example.com',
                        'https://', '', None, 'https://example.com:99999'):
            with self.subTest(raw=refused):
                self.assertFalse(public_origin(refused))

    def test_choices_are_the_database_addresses_over_https(self):
        origins = self.env['connect.settings']._textable_public_origins(self.env.company)
        self.assertEqual(origins, [(DB_ORIGIN, 'database address')])
        params = self.env['ir.config_parameter'].sudo()
        params.set_param('web.base.url', 'https://www.example.com/')
        origins = dict(self.env['connect.settings']._textable_public_origins(self.env.company))
        self.assertEqual(list(origins), [DB_ORIGIN, 'https://www.example.com'])
        labels = dict(self._wizard()._selection_relay_origin())
        self.assertEqual(labels[DB_ORIGIN], 'odoo.example.com (database address)')

    def test_choices_include_the_companys_website_domains(self):
        if 'website' not in self.env:
            self.skipTest('website is not installed')
        Website = self.env['website'].sudo()
        mine = Website.create({'name': 'Mine', 'domain': 'https://shop.example.com',
                               'company_id': self.env.company.id})
        other_company = self.env['res.company'].create({'name': 'Other website company'})
        Website.create({'name': 'Theirs', 'domain': 'https://theirs.example.com',
                        'company_id': other_company.id})
        origins = dict(self.env['connect.settings']._textable_public_origins(self.env.company))
        self.assertIn('https://shop.example.com', origins)
        self.assertEqual(origins['https://shop.example.com'], 'website %s' % mine.name)
        self.assertNotIn('https://theirs.example.com', origins)
        self.assertIn(DB_ORIGIN, origins)
        wizard = self._wizard()
        self._advance(wizard, 2)
        wizard.write({'relay_origin': 'https://shop.example.com'})
        wizard.action_continue()
        wizard.action_issue_relay()
        self.assertTrue(wizard.relay_url.startswith('https://shop.example.com' + RELAY_ROUTE_PREFIX))
        with self.assertRaises(UserError), self.env.cr.savepoint():
            wizard.write({'relay_origin': 'https://theirs.example.com'})

    def test_a_domain_a_website_designer_wrote_is_not_offered(self):
        if 'website' not in self.env:
            self.skipTest('website is not installed')
        site = self.env['website'].sudo().create({'name': 'Designed', 'company_id': self.env.company.id,
                                                  'domain': 'https://shop.example.com'})
        self.assertIn('https://shop.example.com',
                      dict(self.env['connect.settings']._textable_public_origins(self.env.company)))
        designer = new_test_user(self.env, login='designer-' + self.run_tag,
                                 groups='base.group_user,website.group_website_designer')
        site.with_user(designer).write({'domain': 'https://designer.example.net'})
        origins = dict(self.env['connect.settings']._textable_public_origins(self.env.company))
        self.assertNotIn('https://designer.example.net', origins)
        self.assertEqual(list(origins), [DB_ORIGIN])

    def test_a_number_in_another_company_gets_that_companys_addresses(self):
        if 'website' not in self.env:
            self.skipTest('website is not installed')
        second = self.env['res.company'].create({'name': 'Onboarding second website'})
        self.admin.company_ids = [(4, second.id)]
        Website = self.env['website'].sudo()
        Website.create({'name': 'Here', 'domain': 'https://here.example.com', 'company_id': self.env.company.id})
        Website.create({'name': 'There', 'domain': 'https://there.example.com', 'company_id': second.id})
        Model = self.env['connect.textable.onboarding'].with_user(self.admin).with_context(
            allowed_company_ids=[self.env.company.id, second.id])
        offered = dict(Model._selection_relay_origin())
        self.assertIn('https://there.example.com', offered)
        defaults = Model.default_get(['relay_origin'])
        self.assertEqual(defaults['relay_origin'], 'https://here.example.com')
        wizard = Model.create(dict(defaults, company_id=second.id))
        self.assertEqual(wizard.relay_origin, 'https://there.example.com')
        with self.assertRaises(UserError), self.env.cr.savepoint():
            wizard.write({'relay_origin': 'https://here.example.com'})
        wizard.write({'company_id': self.env.company.id})
        self.assertEqual(wizard.relay_origin, 'https://here.example.com')

    def test_a_typed_address_is_refused(self):
        wizard = self._wizard()
        self._advance(wizard, 2)
        for typed in ('https://attacker.example.net', 'http://odoo.example.com', 'odoo.example.com'):
            with self.subTest(typed=typed), self.assertRaises(UserError), self.env.cr.savepoint():
                wizard.write({'relay_origin': typed})
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self.env['connect.textable.onboarding'].with_user(self.admin).create(
                {'number_id': self.number_a.id, 'relay_origin': 'https://attacker.example.net'})
        with self.assertRaises(UserError):
            self.env['connect.textable.relay'].with_user(self.admin)._textable_rotate(
                TEXTABLE_USER_A, origin='https://attacker.example.net')
        self.assertFalse(self._relay())

    def test_changing_the_address_later_goes_back_to_step_two(self):
        self.env['ir.config_parameter'].sudo().set_param('web.base.url', 'https://www.example.com')
        wizard = self._wizard()
        self._advance(wizard, 4)
        wizard.write({'relay_origin': 'https://www.example.com'})
        self.assertEqual(wizard.step, '2')
        self.assertEqual(set(wizard.evidence), {'1'})

    def test_no_https_address_cannot_continue(self):
        self.env['ir.config_parameter'].sudo().set_param('connect.api_url', 'http://odoo.example.com')
        wizard = self._wizard()
        self.assertFalse(wizard.relay_origin)
        wizard.action_continue()
        with self.assertRaises(UserError):
            wizard.action_continue()
        self.assertEqual(wizard.step, '2')

    # ------------------------------------------------------------------
    # Step 3: the relay URL
    # ------------------------------------------------------------------

    def test_relay_url_is_made_on_the_picked_address_and_shown_once(self):
        wizard = self._wizard()
        self._advance(wizard, 3)
        fake = FakeTextable()
        with capture_logs() as logs, fake.installed():
            wizard.action_issue_relay()
        url = wizard.relay_url
        self.assertTrue(url.startswith(DB_ORIGIN + RELAY_ROUTE_PREFIX))
        token = url[len(DB_ORIGIN + RELAY_ROUTE_PREFIX):]
        relay = self._relay()
        self.assertEqual(relay.token_hash, relay_token_hash(token))
        self.assertEqual(relay.public_origin, DB_ORIGIN)
        self.assertEqual(wizard.relay_issued_on, 'odoo.example.com')
        self.assertEqual(wizard.evidence['3']['status'], 'created')
        self.assertFalse(fake.calls)
        logs.assert_clean(self, token)
        self.assertNotIn(token, json.dumps(wizard.evidence))
        self.assertNotIn(token, wizard.summary)
        wizard.action_continue()
        self.assertFalse(wizard.relay_url)
        wizard.action_back()
        self.assertEqual(wizard.step, '3')
        self.assertFalse(wizard.relay_url)
        self.assertTrue(wizard.relay_ready)

    def test_replacing_the_relay_url_stops_the_old_one(self):
        wizard = self._wizard()
        self._advance(wizard, 3)
        wizard.action_issue_relay()
        first = wizard.relay_url
        wizard.action_issue_relay()
        second = wizard.relay_url
        self.assertNotEqual(first, second)
        Relay = self.env['connect.textable.relay']
        self.assertFalse(Relay._textable_match_token(first.rsplit('/', 1)[1])[1])
        self.assertEqual(Relay._textable_match_token(second.rsplit('/', 1)[1])[1], self._relay())

    def test_an_existing_relay_can_be_kept(self):
        self.env['connect.textable.relay'].with_user(self.admin)._textable_rotate(TEXTABLE_USER_A)
        wizard = self._wizard()
        self._advance(wizard, 3)
        self.assertTrue(wizard.relay_ready)
        hashed = self._relay().token_hash
        wizard.action_continue()
        self.assertEqual(wizard.step, '4')
        self.assertEqual(self._relay().token_hash, hashed)

    def test_relay_url_field_is_for_system_administrators_only(self):
        self.assertEqual(self.env['connect.textable.onboarding']._fields['relay_url'].groups,
                         'base.group_system')

    def test_another_administrator_cannot_read_the_relay_url(self):
        wizard = self._wizard()
        self._advance(wizard, 3)
        wizard.action_issue_relay()
        self.assertTrue(wizard.relay_url)
        other = new_test_user(self.env, login='peek-onboarding-' + self.run_tag,
                              groups='base.group_user,base.group_system')
        Model = self.env['connect.textable.onboarding'].with_user(other)
        self.assertFalse(Model.search_read([], ['relay_url']))
        with self.assertRaises(AccessError):
            wizard.with_user(other).read(['relay_url'])

    # ------------------------------------------------------------------
    # Authority and state
    # ------------------------------------------------------------------

    def test_state_and_context_cannot_grant_authority(self):
        Model = self.env['connect.textable.onboarding'].with_user(self.admin)
        vals = {'company_id': self.env.company.id, 'intended_account': 'synthetic'}
        for forged in ({'step': '5'}, {'finished': True}, {'evidence': {'4': {'status': 'verified'}}},
                       {'binding': 'forged'}, {'relay_url': 'https://x/textable/webhook/relay/t'},
                       {'verify_message_id': 1}):
            with self.subTest(forged=forged), self.assertRaises(AccessError):
                Model.create(dict(vals, **forged))
        wizard = Model.with_context(default_step='5', default_finished=True,
                                    default_evidence={'3': 'forged'},
                                    default_relay_url='https://forged').create(vals)
        self.assertEqual(wizard.step, '1')
        self.assertFalse(wizard.finished)
        self.assertFalse(wizard.evidence)
        self.assertFalse(wizard.relay_url)
        for forged in ({'step': '5'}, {'evidence': {}}, {'finished': True}, {'relay_url': 'x'}):
            with self.subTest(forged=forged), self.assertRaises(AccessError):
                wizard.with_context(onboarding_authorized=True).write(forged)
        with self.assertRaises(UserError):
            wizard.action_finish()

    def test_all_public_actions_recheck_real_actor_before_parameters(self):
        wizard = self._wizard()
        methods = ('action_continue', 'action_back', 'action_check_connection', 'action_create_number',
                   'action_issue_relay', 'action_verify_relay', 'action_refresh_relay',
                   'action_confirm_organization', 'action_finish')
        with patch.object(type(self.env['ir.config_parameter']), 'get_param') as read, \
                patch.object(type(self.env['connect.textable.relay']), '_textable_rotate') as rotate:
            for method in methods:
                with self.subTest(method=method), self.assertRaises(AccessError):
                    getattr(wizard.with_user(self.sender_user).sudo(), method)()
            with self.assertRaises(AccessError):
                self.number_a.with_user(self.sender_user).sudo().action_textable_onboarding()
            read.assert_not_called()
            rotate.assert_not_called()

    def test_other_admin_cannot_use_another_actors_wizard(self):
        other = new_test_user(self.env, login='other-onboarding-' + self.run_tag,
                              groups='base.group_user,base.group_system')
        with self.assertRaises(AccessError):
            self._wizard().with_user(other).action_continue()

    def test_company_and_number_access_before_credential_read(self):
        wizard = self._wizard()
        foreign = self.env['res.company'].create({'name': 'Onboarding foreign'})
        self.number_a.company_id = foreign
        with watch_parameter_reads(self.env) as reads:
            with self.assertRaises(AccessError):
                wizard.action_check_connection()
            with self.assertRaises(AccessError):
                wizard.with_context(allowed_company_ids=[foreign.id]).action_check_connection()
        self.assertEqual(credential_reads(reads), [])

    def test_selected_company_must_be_enabled_even_if_actor_has_it(self):
        second = self.env['res.company'].create({'name': 'Onboarding second'})
        self.admin.company_ids = [(4, second.id)]
        Model = self.env['connect.textable.onboarding'].with_user(self.admin).with_context(
            allowed_company_ids=[self.env.company.id])
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            Model.create({'company_id': second.id, 'intended_account': 'synthetic'})

    def test_binding_changes_invalidate_before_transport(self):
        for field, value in (('textable_user_id', 'changed-user'),
                             ('phone_number', '+12015550129'), ('active', False)):
            with self.subTest(field=field), self.env.cr.savepoint():
                original = self.number_a[field]
                wizard = self._wizard()
                with FakeTextable(200).installed():
                    wizard.action_check_connection()
                self.assertIn('1', wizard.evidence)
                self.number_a[field] = value
                fake = FakeTextable()
                with fake.installed():
                    result = wizard.action_check_connection()
                self.assertFalse(fake.calls)
                self.assertEqual(result['res_id'], wizard.id)
                self.assertEqual(wizard.step, '1')
                self.assertFalse(wizard.evidence)
                self.number_a[field] = original

    def test_binding_change_before_relay_issue_rotates_nothing(self):
        wizard = self._wizard()
        self._advance(wizard, 3)
        self.number_a.textable_user_id = 'moved-user'
        with patch.object(type(self.env['connect.textable.relay']), '_textable_rotate') as rotate:
            wizard.action_issue_relay()
        rotate.assert_not_called()
        self.assertEqual(wizard.step, '1')

    def test_tenant_change_invalidates_all_progress(self):
        wizard = self._wizard()
        self._advance(wizard, 3)
        self.env['connect.settings'].set_param('textable_base_url', 'https://changed.textable.app')
        wizard.action_back()
        self.assertFalse(wizard.evidence)
        self.assertEqual(wizard.step, '1')

    def test_number_selection_denial_precedes_account_read(self):
        wizard = self.env['connect.textable.onboarding'].with_user(self.admin).create({})
        with patch.object(type(self.number_a), 'check_access', side_effect=AccessError('Denied')):
            with self.assertRaises(AccessError), self.env.cr.savepoint():
                wizard.write({'number_id': self.number_a.id})

    def test_onchange_populates_account_and_company_switch_clears_number(self):
        Model = self.env['connect.textable.onboarding'].with_user(self.admin)
        wizard = Model.new({'company_id': self.env.company.id, 'number_id': self.number_a.id})
        wizard._onchange_number()
        self.assertEqual(wizard.intended_account, self.number_a.textable_user_id)
        second = self.env['res.company'].create({'name': 'Selection company'})
        self.admin.company_ids = [(4, second.id)]
        wizard = wizard.with_context(allowed_company_ids=[self.env.company.id, second.id])
        wizard.company_id = second
        wizard._onchange_number()
        self.assertFalse(wizard.number_id)
        self.assertFalse(wizard.intended_account)

    def test_child_creation_keeps_existing_acl(self):
        wizard = self._wizard()
        with self.assertRaises(AccessError):
            wizard.action_create_number()
        self.admin.group_ids = [(4, self.env.ref('connect.group_admin').id)]
        action = wizard.action_create_number()
        self.assertEqual(action['type'], 'ir.actions.act_url')
        self.assertEqual(action['target'], 'new')
        self.assertEqual(action['url'], '/odoo/action-%s' %
                         self.env.ref('connect_textable.action_connect_textable_number').id)

    # ------------------------------------------------------------------
    # Step 1: connection check
    # ------------------------------------------------------------------

    def test_probe_exactly_one_get_and_unknown_is_not_success(self):
        wizard = self._wizard()
        for answer, status in ((200, 'connected'), (403, 'blocked'),
                               (requests.exceptions.ReadTimeout('SECRET'), 'unknown')):
            fake = FakeTextable(answer)
            with fake.installed():
                wizard.action_check_connection()
            self.assertEqual(len(fake.calls), 1)
            request = fake.calls[0].request
            self.assertEqual(request.method, 'GET')
            self.assertTrue(request.url.endswith('/api/canned-responses'))
            self.assertEqual(wizard.evidence['1']['status'], status)
            self.assertNotIn('SECRET', wizard.summary)
        self.assertEqual(wizard.step, '1')

    def test_missing_credentials_are_blocked_without_transport(self):
        self.env['ir.config_parameter'].sudo().set_param(
            self.number_a._credential_parameter_key('api_key'), False)
        wizard = self._wizard()
        fake = FakeTextable()
        with fake.installed():
            wizard.action_check_connection()
        self.assertFalse(fake.calls)
        self.assertEqual(wizard.evidence['1']['status'], 'blocked')

    # ------------------------------------------------------------------
    # Step 4: verification
    # ------------------------------------------------------------------

    def _arm(self, answer=200):
        self.env['connect.settings'].set_param('textable_organization_id', False)
        wizard = self._wizard()
        self._advance(wizard, 4)
        wizard.write({'test_recipient': CONTACT})
        self.assertEqual(wizard.step, '4')
        fake = FakeTextable(answer)
        with self.enter_registry_test_mode(), fake.installed():
            wizard.action_verify_relay()
        self.assertEqual(len(fake.calls), 1)
        self._relay().invalidate_recordset()
        return wizard, json.loads(fake.calls[0].request.body)['message']

    def test_verification_echo_teaches_the_organization_id(self):
        wizard, body = self._arm()
        self.assertEqual(wizard.verify_status, 'waiting')
        self.assertEqual(self._echo(body), 'held')
        self.assertFalse(self._messages(message_sid='echo-%s-%s' % (self.run_tag, len(body))))
        self.assertFalse(self.env['connect.settings']._textable_organization_id())
        wizard.invalidate_recordset()
        self.assertEqual(wizard.verify_status, 'confirm')
        self.assertEqual(wizard.observed_organization, 'org-learned-%s' % self.run_tag)
        wizard.action_confirm_organization()
        self.assertEqual(self.env['connect.settings']._textable_organization_id(),
                         'org-learned-%s' % self.run_tag)
        self.assertEqual(wizard.verify_status, 'verified')
        # The key is spent: a replay is checked against the configured id like any post.
        self.assertEqual(self._echo(body, TextableOrganizationID='org-replayed'), 'refused')
        wizard.action_continue()
        self.assertEqual(wizard.step, '5')

    def test_with_an_organization_the_echo_itself_verifies(self):
        wizard = self._wizard()
        self._advance(wizard, 4)
        wizard.write({'test_recipient': CONTACT})
        fake = FakeTextable(200)
        with self.enter_registry_test_mode(), fake.installed():
            wizard.action_verify_relay()
        self.assertEqual(len(fake.calls), 1)
        body = json.loads(fake.calls[0].request.body)['message']
        self.assertFalse(self._relay().discovery_key)
        wizard.action_refresh_relay()
        self.assertEqual(wizard.verify_status, 'waiting')
        with self.assertRaises(UserError), self.env.cr.savepoint():
            wizard.action_continue()
        # An echo of some other text verifies nothing.
        self.assertEqual(self._echo(body + ' other', TextableOrganizationID=ORG_ID,
                                    MessageID='other-%s' % self.run_tag), 'ok')
        wizard.invalidate_recordset()
        wizard.action_refresh_relay()
        self.assertEqual(wizard.verify_status, 'waiting')
        self.assertEqual(self._echo(body, TextableOrganizationID=ORG_ID), 'ok')
        wizard.invalidate_recordset()
        wizard.action_refresh_relay()
        self.assertEqual(wizard.verify_status, 'verified')
        self.assertTrue(wizard.verify_message_id.sudo().message_sid)
        with self.assertRaises(UserError):
            wizard.action_confirm_organization()

    def test_only_the_exact_echo_is_held(self):
        wizard, body = self._arm()
        self.assertEqual(self._echo(body + ' '), 'refused')
        self.assertEqual(self._echo(body, MessageDirection='in', ToNumber=SENDER_A,
                                    FromNumber=CONTACT), 'refused')
        self.assertEqual(self._echo(body, ToNumber='+12025550999'), 'refused')
        self.assertEqual(self._echo(body, TextableUserID='tx-user-bravo'), 'refused')
        self.assertEqual(self._echo(body, TextableOrganizationID=''), 'refused')
        self.assertEqual(self._echo(body, FromNumber='+12015550999'), 'refused')
        with self.assertRaises(UserError):
            wizard.action_confirm_organization()
        self.assertFalse(self.env['connect.settings']._textable_organization_id())

    def test_echo_spelling_without_plus_matches(self):
        _wizard, body = self._arm()
        self.assertEqual(self._echo(body, ToNumber=CONTACT.lstrip('+'),
                                    FromNumber=SENDER_A.lstrip('+')), 'held')

    def test_expired_window_holds_nothing(self):
        _wizard, body = self._arm()
        relay = self._relay()
        relay.discovery_until = fields.Datetime.now() - timedelta(seconds=1)
        self.assertEqual(self._echo(body), 'refused')
        self.assertFalse(relay.discovered_organization)

    def test_rejected_verification_awaits_nothing(self):
        wizard, body = self._arm(400)
        self.assertEqual(wizard.evidence['4']['status'], 'not sent')
        self.assertEqual(wizard.verify_status, 'failed')
        self.assertFalse(self._relay().discovery_key)
        self.assertEqual(self._echo(body), 'refused')

    def test_unknown_verification_still_awaits_its_echo(self):
        wizard, body = self._arm(requests.ReadTimeout('slow'))
        self.assertEqual(wizard.verify_status, 'waiting')
        self.assertTrue(self._relay().discovery_key)
        self.assertEqual(self._echo(body), 'held')

    def test_confirmation_needs_this_wizards_text(self):
        _wizard, body = self._arm()
        self.assertEqual(self._echo(body), 'held')
        other = self._wizard()
        self._advance(other, 4)
        with self.assertRaises(UserError):
            other.action_confirm_organization()

    def test_verification_needs_a_relay_and_a_handset(self):
        wizard = self._wizard()
        self._advance(wizard, 4)
        fake = FakeTextable()
        with fake.installed(), self.assertRaises(UserError), self.env.cr.savepoint():
            wizard.action_verify_relay()
        self._relay().token_hash = False
        wizard.write({'test_recipient': CONTACT})
        with fake.installed(), self.assertRaises(UserError), self.env.cr.savepoint():
            wizard.action_verify_relay()
        self.assertFalse(fake.calls)

    def test_recipient_entry_keeps_committed_steps(self):
        wizard = self._wizard()
        self._advance(wizard, 4)
        wizard.write({'test_recipient': CONTACT})
        self.assertEqual(wizard.step, '4')
        self.assertIn('3', wizard.evidence)
