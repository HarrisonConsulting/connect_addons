# -*- coding: utf-8 -*-
"""Both VoiceTel setup decks, with VoiceTel replaced by a stand-in. No call, no real account."""
from unittest.mock import MagicMock, patch

from voiceml.exceptions import ApiError, AuthenticationError

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

SID = 'connect_voicetel.account_sid'
KEY = 'connect_voicetel.api_key'


def settings_class(env):
    return type(env['connect.settings'])


class DeckCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.admin = new_test_user(cls.env, login='vt_deck_admin',
                                  groups='base.group_user,base.group_system,connect.group_user')
        cls.plain = new_test_user(cls.env, login='vt_deck_plain', groups='base.group_user,connect.group_user')
        cls.icp = cls.env['ir.config_parameter'].sudo()
        cls.Settings = cls.env['connect.settings'].sudo()
        cls.env['connect.tool'].sudo().search([('adapter', '=', 'voicetel')]).write({'active': False})
        cls.icp.search([('key', 'in', [SID, KEY])]).unlink()
        row = cls.Settings.search([], limit=1) or cls.Settings.create({})
        row.with_context(skip_protected_fields=True, skip_icp_sync=True).write(
            {'voicetel_api_key': False, 'voicetel_account_sid': False})
        cls.icp.search([('key', 'in', ['connect.voicetel_api_key', 'connect.voicetel_account_sid'])]).unlink()

    def _account(self):
        self.icp.set_param(SID, 'ACdeck')
        self.icp.set_param(KEY, 'synthetic-deck-key')


@tagged('post_install', '-at_install')
class TestCompanyDeck(DeckCase):

    def _deck(self, **vals):
        return self.env['connect.voicetel.onboarding'].with_user(self.admin).create(vals)

    def _to_step(self, step):
        deck = self._deck()
        self._account()
        deck._store({'step': step, 'binding': deck._fingerprint()})
        return deck

    def test_only_a_system_administrator(self):
        with self.assertRaisesRegex(AccessError, 'Only a system administrator can set up VoiceTel'):
            self.env['connect.voicetel.onboarding'].with_user(self.plain).sudo().create({})

    def test_progress_is_kept_by_the_server(self):
        with self.assertRaises(AccessError):
            self._deck(step='5')
        deck = self.env['connect.voicetel.onboarding'].with_user(self.admin).with_context(
            default_step='5', default_finished=True).create({})
        self.assertEqual(deck.step, '1')
        self.assertFalse(deck.finished)
        for vals in ({'step': '5'}, {'finished': True}, {'evidence': {}}, {'binding': 'x'}):
            with self.assertRaises(AccessError):
                deck.write(vals)

    def test_someone_elses_deck(self):
        other = new_test_user(self.env, login='vt_deck_other', groups='base.group_user,base.group_system')
        deck = self._deck()
        with self.assertRaisesRegex(AccessError, 'your own'):
            deck.with_user(other).action_continue()

    def test_step_one_needs_a_saved_account(self):
        deck = self._deck()
        with self.assertRaisesRegex(UserError, 'on the Settings screen'):
            deck.action_continue()
        self.assertEqual(deck.step, '1')
        self._account()
        deck = self._deck()
        deck.action_continue()
        self.assertEqual(deck.step, '2')

    def test_an_old_account_counts_and_nothing_rewrites_it(self):
        row = self.Settings.search([], limit=1)
        row.with_context(skip_protected_fields=True, skip_icp_sync=True).write(
            {'voicetel_api_key': 'old-key', 'voicetel_account_sid': 'ACold'})
        deck = self._deck()
        deck.action_continue()
        self.assertEqual(deck.step, '2')
        self.assertFalse(self.icp.search_count([('key', 'in', [SID, KEY])]))

    def test_changing_the_key_sends_setup_back(self):
        deck = self._to_step('3')
        self.icp.set_param(KEY, False)
        deck.action_continue()
        self.assertEqual(deck.step, '1')
        self.assertIn('went back to the start', deck.notice)

    def _check(self, deck, **fake):
        client = MagicMock()
        client.balance.fetch = MagicMock(**fake)
        with patch.object(settings_class(self.env), 'get_voicetel_client', return_value=client):
            deck.action_check_connection()
        return client

    def test_the_check_only_reads_and_needs_an_answer(self):
        deck = self._to_step('2')
        with self.assertRaisesRegex(UserError, 'Check the connection first'):
            deck.action_continue()
        client = self._check(deck)
        self.assertEqual(deck.evidence['2']['status'], 'reached')
        self.assertEqual([call[0] for call in client.mock_calls], ['balance.fetch'])
        deck.action_continue()
        self.assertEqual(deck.step, '3')

    def test_failed_checks_say_so_and_stop(self):
        cases = [
            (AuthenticationError('no', status_code=401), 'refused', 'did not accept'),
            (ApiError('boom', status_code=500), 'failed', 'answered with an error'),
            (ConnectionError('down'), 'failed', 'could not reach'),
        ]
        for error, status, words in cases:
            with self.subTest(status=words):
                deck = self._to_step('2')
                self._check(deck, side_effect=error)
                self.assertEqual(deck.evidence['2']['status'], status)
                self.assertIn(words, deck.summary)
                with self.assertRaises(UserError):
                    deck.action_continue()

    def test_a_check_with_no_balance_does_not_claim_the_key_is_right(self):
        deck = self._to_step('2')
        self._check(deck, side_effect=ApiError('none', status_code=404))
        self.assertEqual(deck.evidence['2']['status'], 'answered')
        self.assertIn('does not prove', deck.summary)
        deck.action_continue()
        self.assertEqual(deck.step, '3')

    def test_the_evidence_never_holds_the_key(self):
        deck = self._to_step('2')
        self._check(deck, side_effect=ApiError('synthetic-deck-key', status_code=500))
        self.assertNotIn('synthetic-deck-key', str(deck.evidence))
        self.assertNotIn('synthetic-deck-key', deck.summary)
        self.assertNotIn('synthetic-deck-key', deck.binding)

    def test_bringing_the_account_in_needs_the_tick(self):
        deck = self._to_step('3')
        SettingsClass = settings_class(self.env)
        with patch.object(SettingsClass, 'voicetel_sync') as sync, \
                patch.object(type(self.env['connect.voicetel.number']), 'search_count', return_value=2):
            with self.assertRaisesRegex(UserError, 'Tick the box'):
                deck.action_bring_in_account()
            sync.assert_not_called()
            deck.confirm_sync = True
            deck.action_bring_in_account()
            sync.assert_called_once()
        self.assertFalse(deck.confirm_sync)
        self.assertIn('2 number(s)', deck.summary)

    def test_continuing_never_syncs(self):
        deck = self._to_step('3')
        self.env['connect.voicetel.number'].sudo().create({'phone_number': '+13125550101'})
        with patch.object(settings_class(self.env), 'voicetel_sync') as sync:
            deck.action_continue()
        sync.assert_not_called()
        self.assertEqual(deck.step, '4')

    def test_no_numbers_stops_in_words(self):
        deck = self._to_step('3')
        with patch.object(type(self.env['connect.voicetel.number']), 'search_count', return_value=0):
            with self.assertRaisesRegex(UserError, 'no VoiceTel numbers yet'):
                deck.action_continue()

    def test_the_system_is_named_once_and_shared(self):
        deck = self._to_step('4')
        deck.system_name = 'Front desk'
        deck.action_continue()
        tool = self.env['connect.tool'].sudo().search([('adapter', '=', 'voicetel')])
        self.assertEqual(tool.name, 'Front desk')
        self.assertFalse(tool.company_id)
        again = self._to_step('4')
        again.system_name = 'Other'
        again.action_continue()
        self.assertEqual(self.env['connect.tool'].sudo().search([('adapter', '=', 'voicetel')]), tool)

    def test_finishing_places_no_call_and_claims_nothing(self):
        deck = self._to_step('5')
        with patch.object(settings_class(self.env), 'originate_call') as call, \
                patch.object(settings_class(self.env), 'get_voicetel_client') as client:
            deck.action_finish()
        call.assert_not_called()
        client.assert_not_called()
        self.assertTrue(deck.finished)
        self.assertEqual(deck.evidence['5']['status'], 'not checked')


@tagged('post_install', '-at_install')
class TestPersonDeck(DeckCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Settings.set_param('voicetel_phone_enabled', True)
        cls.Settings.set_param('voicetel_auto_sync', True)
        cls.tool = cls.env['connect.tool'].sudo().create(
            {'name': 'Desk phones', 'adapter': 'voicetel', 'company_id': False})
        with patch.object(settings_class(cls.env), 'get_voicetel_client', return_value=None):
            cls.domain = cls.env['connect.voicetel.domain'].sudo().with_context(no_voicetel_create=True).create({
                'friendly_name': 'AAA deck', 'subdomain': 'vtdeck', 'sid': 'SD' + '1' * 32, 'cred_list_sid': 'CL' + '1' * 32})
        cls.caller = cls.env['connect.voicetel.outgoing_callerid'].sudo().create(
            {'friendly_name': 'Main', 'number': '+13125550199', 'status': 'validated'})
        cls.person = new_test_user(cls.env, login='vt.person-1', name='Pat Person',
                                   groups='base.group_user,connect.group_user')

    def _deck(self, **vals):
        return self.env['connect.voicetel.person.onboarding'].with_user(self.admin).create(vals)

    def _to_confirm(self, person=None, caller=True):
        deck = self._deck(user_id=(person or self.person).id)
        deck.action_continue()
        deck.action_continue()
        if caller:
            deck.caller_id_id = self.caller
        deck.action_continue()
        self.assertEqual(deck.step, '4')
        return deck

    def _finish(self, deck, sid='CR' + '2' * 32):
        with patch.object(type(self.env['connect.user']), '_voicetel_create_sip_account',
                          return_value=sid) as create:
            deck.action_finish()
        return create

    def _connect_user(self, person=None):
        return self.env['connect.user'].sudo().search([('user', '=', (person or self.person).id)])

    def test_only_a_system_administrator(self):
        with self.assertRaisesRegex(AccessError, 'Only a system administrator'):
            self.env['connect.voicetel.person.onboarding'].with_user(self.plain).sudo().create({})

    def test_nothing_is_written_before_the_last_step(self):
        deck = self._to_confirm()
        self.assertFalse(self._connect_user().tool_assignment_ids)
        self.assertFalse(self._connect_user().voicetel_username)

    def test_the_whole_way_through(self):
        deck = self._to_confirm()
        self.assertEqual(deck.sign_in_name, 'vtperson1')
        create = self._finish(deck)
        create.assert_called_once()
        user = self._connect_user()
        self.assertEqual(user.voicetel_username, 'vtperson1')
        self.assertEqual(user.voicetel_domain, self.domain)
        self.assertEqual(user.voicetel_outgoing_callerid, self.caller)
        self.assertTrue(user.voicetel_sip_enabled and user.voicetel_phone_enabled)
        self.assertEqual(user.voicetel_sid, 'CR' + '2' * 32)
        row = user.tool_assignment_ids
        self.assertEqual((row.tool_id, row.role, row.use), (self.tool, 'active', 'voice'))
        self.assertTrue(deck.finished)
        self.assertNotIn(user.voicetel_password, str(deck.evidence))
        self.assertNotIn(user.voicetel_password, deck.summary)

    def test_it_is_a_line(self):
        self._finish(self._to_confirm())
        self.assertEqual(self._connect_user()._phone_line_tools(), self.tool)

    def test_a_refusal_here_reaches_nothing_at_voicetel(self):
        deck = self._to_confirm()
        Deck = type(self.env['connect.voicetel.person.onboarding'])
        with patch.object(Deck, '_assign_line', side_effect=UserError('no')):
            with self.assertRaises(UserError):
                create = self._finish(deck)
        self.assertFalse(self._connect_user().voicetel_username)

    def test_what_they_use_today_stays_first(self):
        twilio = self.env['connect.tool'].sudo().search([('adapter', '=', 'twilio')], limit=1) \
            or self.env['connect.tool'].sudo().create({'name': 'Tw', 'adapter': 'twilio', 'company_id': False})
        user = self.env['connect.user'].sudo().create({'user': self.person.id})
        self.env['connect.user.tool'].sudo().create(
            {'user_id': user.id, 'tool_id': twilio.id, 'role': 'active', 'use': 'both', 'sequence': 10})
        self._finish(self._to_confirm())
        user.invalidate_recordset()
        self.assertEqual(user.originate_provider, 'twilio')
        self.assertEqual(user.message_provider, 'twilio')
        self.assertEqual(user.first_tool('voice'), twilio)
        self.assertEqual(user._phone_line_tools(), twilio | self.tool)

    def test_a_stored_selection_with_no_row_is_made_explicit(self):
        twilio = self.env['connect.tool'].sudo().search([('adapter', '=', 'twilio')], limit=1) \
            or self.env['connect.tool'].sudo().create({'name': 'Tw', 'adapter': 'twilio', 'company_id': False})
        self.env['connect.tool'].sudo().search([('adapter', '=', 'twilio'), ('id', '!=', twilio.id)]).write({'active': False})
        user = self.env['connect.user'].sudo().create(
            {'user': self.person.id, 'originate_provider': 'twilio', 'message_provider': 'voicetel'})
        self._finish(self._to_confirm())
        user.invalidate_recordset()
        self.assertEqual(user.originate_provider, 'twilio')
        self.assertEqual(user.message_provider, 'voicetel')
        self.assertEqual([(row.tool_id, row.use) for row in user.ordered_tools('voice')],
                         [(twilio, 'voice'), (self.tool, 'both')])

    def test_someone_already_texting_on_voicetel_gets_one_row(self):
        user = self.env['connect.user'].sudo().create(
            {'user': self.person.id, 'originate_provider': 'voicetel', 'message_provider': 'voicetel'})
        self._finish(self._to_confirm())
        user.invalidate_recordset()
        self.assertEqual(len(user.tool_assignment_ids), 1)
        self.assertEqual(user.tool_assignment_ids.use, 'both')
        self.assertEqual(user.message_provider, 'voicetel')

    def test_a_row_in_another_role_refuses(self):
        user = self.env['connect.user'].sudo().create({'user': self.person.id})
        self.env['connect.user.tool'].sudo().create(
            {'user_id': user.id, 'tool_id': self.tool.id, 'role': 'backup', 'use': 'voice', 'sequence': 10})
        deck = self._to_confirm()
        with self.assertRaisesRegex(UserError, 'backup or for texts'):
            self._finish(deck)

    def test_a_system_administrator_with_no_connect_group_can_do_it(self):
        admin = new_test_user(self.env, login='vt_deck_sys', groups='base.group_user,base.group_system')
        Deck = self.env['connect.voicetel.person.onboarding'].with_user(admin)
        deck = Deck.create({'user_id': self.person.id})
        self.assertEqual(deck.domain_id, self.domain)
        self.assertTrue(deck.domain_id.display_name)
        deck.action_continue()
        deck.action_continue()
        deck.caller_id_id = self.caller
        self.assertTrue(deck.caller_id_id.display_name)
        deck.action_continue()
        self._finish(deck)
        self.assertTrue(deck.finished)

    def test_refusals_at_each_step_are_in_words(self):
        deck = self._deck()
        with self.assertRaisesRegex(UserError, 'Choose a person'):
            deck.action_continue()
        outsider = new_test_user(self.env, login='vt_deck_outsider', groups='base.group_user')
        deck = self._deck(user_id=outsider.id)
        with self.assertRaisesRegex(UserError, 'Connect access'):
            deck.action_continue()
        deck = self._deck(user_id=self.person.id)
        deck.action_continue()
        deck.sign_in_name = 'not ok!'
        with self.assertRaisesRegex(UserError, 'letters and numbers'):
            deck.action_continue()

    def test_no_system_yet_says_run_setup(self):
        self.tool.active = False
        with self.assertRaisesRegex(UserError, 'Run Set up VoiceTel first'):
            self._deck(user_id=self.person.id).action_continue()

    def test_the_browser_phone_being_off_is_said(self):
        self.Settings.set_param('voicetel_phone_enabled', False)
        deck = self._deck(user_id=self.person.id)
        deck.action_continue()
        with self.assertRaisesRegex(UserError, 'browser phone is turned off'):
            deck.action_continue()

    def test_auto_sync_being_off_is_said(self):
        self.Settings.set_param('voicetel_auto_sync', False)
        deck = self._deck(user_id=self.person.id)
        deck.action_continue()
        with self.assertRaisesRegex(UserError, 'Auto Sync is off'):
            deck.action_continue()

    def test_a_taken_name_is_refused(self):
        other = new_test_user(self.env, login='vt_deck_taken', groups='base.group_user,connect.group_user')
        self.env['connect.user'].sudo().with_context(no_voicetel_create=True).create(
            {'user': other.id, 'voicetel_username': 'vtperson1'})
        deck = self._deck(user_id=self.person.id)
        deck.action_continue()
        with self.assertRaisesRegex(UserError, 'Someone else already signs in'):
            deck.action_continue()

    def test_an_existing_sign_in_cannot_be_renamed_and_is_not_recreated(self):
        user = self.env['connect.user'].sudo().with_context(no_voicetel_create=True).create({
            'user': self.person.id, 'voicetel_username': 'kept', 'voicetel_domain': self.domain.id,
            'voicetel_sip_enabled': True, 'voicetel_password': 'synthetic-pw1', 'voicetel_sid': 'CR' + '3' * 32})
        deck = self._deck(user_id=self.person.id)
        deck.action_continue()
        self.assertEqual(deck.sign_in_name, 'kept')
        deck.sign_in_name = 'renamed'
        with self.assertRaisesRegex(UserError, 'cannot be changed here'):
            deck.action_continue()
        deck.sign_in_name = 'kept'
        deck.action_continue()
        deck.caller_id_id = self.caller
        deck.action_continue()
        create = self._finish(deck)
        create.assert_not_called()
        self.assertEqual(user.voicetel_sid, 'CR' + '3' * 32)
        self.assertEqual(user.voicetel_password, 'synthetic-pw1')
        self.assertTrue(user.voicetel_phone_enabled)

    def test_no_caller_id_needs_a_default(self):
        self.env['connect.voicetel.outgoing_callerid'].sudo().search([]).write({'is_default': False})
        deck = self._deck(user_id=self.person.id)
        deck.action_continue()
        deck.action_continue()
        with self.assertRaisesRegex(UserError, 'no default number'):
            deck.action_continue()
        self.caller.is_default = True
        deck.action_continue()
        self.assertEqual(deck.step, '4')

    def test_a_number_voicetel_has_not_validated_is_refused(self):
        waiting = self.env['connect.voicetel.outgoing_callerid'].sudo().create(
            {'friendly_name': 'Waiting', 'number': '+13125550198', 'status': 'pending'})
        deck = self._deck(user_id=self.person.id)
        deck.action_continue()
        deck.action_continue()
        deck.caller_id_id = waiting
        with self.assertRaisesRegex(UserError, 'has not validated'):
            deck.action_continue()

    def test_voicetel_refusing_the_sign_in_is_said(self):
        deck = self._to_confirm()
        with patch.object(type(self.env['connect.user']), '_voicetel_create_sip_account',
                          side_effect=ValidationError('VoiceTel said no')):
            with self.assertRaisesRegex(ValidationError, 'VoiceTel said no'):
                deck.action_finish()

    def test_a_person_changing_midway_sends_setup_back(self):
        deck = self._to_confirm()
        user = self.env['connect.user'].sudo().search([('user', '=', self.person.id)])
        if not user:
            user = self.env['connect.user'].sudo().create({'user': self.person.id})
        twilio = self.env['connect.tool'].sudo().create({'name': 'Tw', 'adapter': 'twilio', 'company_id': False})
        self.env['connect.user.tool'].sudo().create(
            {'user_id': user.id, 'tool_id': twilio.id, 'role': 'active', 'use': 'voice', 'sequence': 10})
        deck.action_finish()
        self.assertEqual(deck.step, '1')
        self.assertIn('Nothing was saved', deck.notice)
        self.assertFalse(user.voicetel_username)
