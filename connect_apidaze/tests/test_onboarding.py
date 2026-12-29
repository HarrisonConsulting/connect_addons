"""Set up calling on the fake phone service: four steps.

The account check is stood in for (tests/deck_helpers.py), so these tests are about the screens.
The real account check has its own tests, and the tour runs it for real.
"""
import json
import re
from unittest.mock import patch

from lxml import etree

from odoo.addons.connect.tools.callback_url import CALLBACK_URL
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import file_open

from ..tools import policy, words
from ..tools.client import Client, ProviderError
from ..tools.parameters import parameter_key
from ..tools.policy import digest
from ..wizard.onboarding import clean_sip_address
from .deck_helpers import stand_in_for_the_account_check, whole_numbers
from .fake_carrier import SMS_URL, FakeCarrier
from .fixtures import live_database, record_call, shell_endpoints

KEY = 'synthetic-deck-key'
SECRET = 'synthetic-deck-secret'
PUBLIC = 'https://odoo.invalid'
MOVED = 'https://voice.invalid'
SIP = 'agent5073@sip.connect.invalid'
OTHER_SIP = 'agent5074@sip.connect.invalid'
LISTED = '+12025550199'
# Words no customer reads, in the screens or in the words file. Whole words, any case.
FORBIDDEN = ('proof', 'P0', 'P1', 'P1r', 'P2', 'P3', 'P3f', 'intent', 'qualification', 'DTMF', 'digits',
             'evidence', 'fixture', 'capability', 'carrier', 'bench', 'APIdaze',
             'GPT', 'OpenAI', 'Gemini')


def visible_text(arch):
    """Everything a person can read in a view: its text and the words in its attributes."""
    root = etree.fromstring(arch.encode() if isinstance(arch, str) else arch)
    found = [text.strip() for text in root.itertext() if text.strip()]
    for node in root.iter():
        for name in ('string', 'placeholder', 'confirm', 'title', 'help', 'alt'):
            if node.get(name):
                found.append(node.get(name))
    return '\n'.join(found)


def forbidden_in(text):
    return sorted({word for word in FORBIDDEN if re.search(r'(?<![A-Za-z0-9])%s(?![A-Za-z0-9])' % re.escape(word),
                                                          text, re.IGNORECASE)})


@tagged('post_install', '-at_install')
class TestOnboarding(TransactionCase):
    def setUp(self):
        super().setUp()
        live_database(self)
        self.admin = new_test_user(self.env, login='apidaze_deck_owner',
                                   groups='base.group_user,base.group_system,connect.group_user')
        self.parameters = self.env['ir.config_parameter'].sudo()
        self.parameters.set_param('connect.api_url', PUBLIC)
        self.Deck = self.env['connect.apidaze.onboarding'].with_user(self.admin)
        self.fake = FakeCarrier().start()
        self.addCleanup(self.fake.stop)
        stand_in_for_the_account_check(self)

    def deck(self, **values):
        return self.Deck.create(dict({'config_id': False, 'plan_name': 'Deck plan'}, **values))

    def type_credentials(self, deck):
        # One key to one plan, so each window gets a key of its own.
        deck.write({'entered_by': 'customer', 'api_key_input': '%s-%d' % (KEY, deck.id), 'secret_input': SECRET})

    def connect(self, deck):
        """Read where calls go, then agree to send them here."""
        deck.action_continue()
        deck.write({'confirm_replace': True})
        deck.action_connect_script()

    def at(self, step, deck=None):
        """Walk a deck to a step the way a person does. The phone service sends calls elsewhere at first."""
        deck = deck or self.deck()
        if deck.step == '1' and int(step) > 1:
            self.type_credentials(deck)
            self.connect(deck)
            self.assertEqual(deck.step, '1')
            deck.action_continue()
        if deck.step == '2' and int(step) > 2:
            deck.write({'caller_number_id': deck.config_id._number_rows().id})
            deck.action_continue()
        if deck.step == '3' and int(step) > 3:
            deck.write({'sip_address': SIP})
            deck.action_continue()
        self.assertEqual(deck.step, str(step))
        return deck

    def already_has(self, deck, bearer):
        """An address connected before this window was opened."""
        deck.config_id.sudo().write({'callback_hash': digest(bearer)})
        deck._store({'binding': deck._fingerprint()})

    def stored(self, deck):
        """Everything the deck's row and its plan keep, as text."""
        self.env.flush_all()
        self.env.cr.execute('SELECT row_to_json(t)::text FROM connect_apidaze_onboarding t WHERE id = %s', [deck.id])
        return self.env.cr.fetchone()[0]

    def endpoints(self):
        return self.env['connect.apidaze.endpoint'].with_context(active_test=False).search(
            [('user_id', '=', self.admin.id)], order='id')

    # Who
    def test_only_a_system_administrator_can_open_it(self):
        other = new_test_user(self.env, login='apidaze_deck_other',
                              groups='base.group_user,base.group_erp_manager,connect.group_user')
        with self.assertRaises(AccessError):
            self.env['connect.apidaze.onboarding'].with_user(other).create({'plan_name': 'No'})
        with self.assertRaisesRegex(AccessError, 'Only a system administrator'):
            self.env['connect.apidaze.onboarding'].with_user(other).sudo().create({'plan_name': 'No'})

    def test_another_administrators_window_is_refused(self):
        deck = self.deck()
        second = new_test_user(self.env, login='apidaze_deck_second',
                               groups='base.group_user,base.group_system')
        with self.assertRaisesRegex(AccessError, 'your own'):
            deck.with_user(second).action_continue()

    def test_progress_is_held_by_the_server(self):
        for values in ({'step': '4'}, {'step_notes': {'3': {'status': 'confirmed'}}}, {'finished': True},
                       {'binding': 'x'}, {'endpoint_id': 1}):
            with self.subTest(values=values), self.assertRaises(AccessError):
                self.deck(**values)
            with self.subTest(values=values), self.assertRaises(AccessError):
                self.deck().write(values)
        forced = self.Deck.with_context(default_step='4', default_step_notes={'3': {}}).create({'plan_name': 'X'})
        self.assertEqual(forced.step, '1')
        self.assertFalse(forced.step_notes)

    def test_it_has_four_steps(self):
        self.assertEqual([step for step, _label in self.Deck._fields['step'].selection], ['1', '2', '3', '4'])
        arch = self.env.ref('connect_apidaze.view_apidaze_onboarding_form').arch
        for number in '1234':
            self.assertIn('o_apidaze_step_%s' % number, arch)
        self.assertNotIn('o_apidaze_step_5', arch)

    # Step 1: the account
    def test_a_new_plan_gets_its_own_service_and_is_made_once(self):
        deck = self.deck()
        self.type_credentials(deck)
        config = deck.config_id
        self.assertEqual((config.name, config.tool_id.name, config.tool_id.adapter, config.company_id),
                         ('Deck plan', 'Deck plan', 'apidaze', self.env.company))
        self.assertFalse(config.enabled or config.dial_enabled or config.callback_ready)
        deck.action_continue()
        self.assertEqual(deck.config_id, config)

    def test_a_plan_needs_a_name_or_a_choice(self):
        with self.assertRaisesRegex(UserError, 'give a new one a name'):
            self.deck(plan_name=False).action_continue()
        with self.assertRaisesRegex(UserError, 'give a new one a name'):
            self.deck(plan_name=False).write({'api_key_input': KEY})

    def test_what_is_typed_goes_to_the_parameters_and_never_to_the_row(self):
        deck = self.deck()
        deck.write({'api_key_input': KEY, 'secret_input': SECRET})
        identity = deck.config_id.customer_identity
        self.assertEqual(self.parameters.get_param(parameter_key(identity, 'api_key')), KEY)
        self.assertEqual(self.parameters.get_param(parameter_key(identity, 'secret')), SECRET)
        self.assertEqual(deck.config_id.application_hash, digest(KEY))
        self.assertTrue(deck.api_key_saved and deck.secret_saved)
        for name in ('api_key_input', 'secret_input'):
            self.assertFalse(deck._fields[name].store)
        read = deck.read(['api_key_input', 'secret_input'])[0]
        self.assertFalse(read['api_key_input'] or read['secret_input'])
        for value in (KEY, SECRET):
            self.assertNotIn(value, self.stored(deck))
            self.assertNotIn(value, json.dumps(deck.step_notes))

    def test_web_save_does_not_send_the_value_back(self):
        deck = self.deck()
        answer = deck.web_save({'secret_input': SECRET}, {'secret_input': {}, 'api_key_input': {}})
        self.assertFalse(answer[0]['secret_input'])

    def test_a_refused_value_is_not_repeated_and_saves_nothing(self):
        deck = self.deck()
        with self.assertRaises(ValidationError) as caught:
            deck.write({'api_key_input': 'not a key!', 'secret_input': SECRET})
        self.assertNotIn('not a key!', str(caught.exception))
        self.assertNotIn(SECRET, str(caught.exception))

    def test_a_credential_can_be_typed_only_while_the_account_is_the_step(self):
        deck = self.at(2)
        with self.assertRaisesRegex(UserError, 'not available'):
            deck.write({'secret_input': SECRET})

    def test_both_are_needed_and_who_typed_them_is_written_down(self):
        deck = self.deck()
        deck.write({'api_key_input': KEY})
        with self.assertRaisesRegex(UserError, 'both'):
            deck.action_continue()
        deck.write({'secret_input': SECRET})
        with self.assertRaisesRegex(UserError, 'who is entering'):
            deck.action_continue()
        deck.write({'entered_by': 'provider'})
        deck.action_continue()
        self.assertEqual(deck.step_notes['1']['entered_by'], 'provider')
        self.assertNotIn(KEY, json.dumps(deck.step_notes))

    def test_only_the_customer_or_their_provider_can_be_named(self):
        self.assertEqual({value for value, _label in self.Deck._fields['entered_by'].selection},
                         {'customer', 'provider'})

    def test_the_screens_name_the_provider_only_once_settings_does(self):
        self.assertEqual((self.deck().provider_name, self.deck().provider_url), (False, False))
        self.parameters.set_param('connect_apidaze.provider_url', 'https://provider.example')
        self.assertEqual(self.deck().provider_url, False)
        self.parameters.set_param('connect_apidaze.provider_name', 'Example Phone Co')
        self.assertEqual((self.deck().provider_name, self.deck().provider_url),
                         ('Example Phone Co', 'https://provider.example'))
        person = self.env['connect.apidaze.person.onboarding'].with_user(self.admin).create({})
        self.assertEqual(person.provider_name, 'Example Phone Co')
        for view in ('view_apidaze_onboarding_form', 'view_apidaze_person_onboarding_form'):
            self.assertIn('invisible="not provider_name"', self.env.ref('connect_apidaze.%s' % view).arch)

    def test_continue_checks_the_account_at_once_and_says_what_it_found(self):
        deck = self.deck()
        self.type_credentials(deck)
        self.check_state = 'connection'
        deck.action_continue()
        self.assertEqual(self.checks, ['connection'])
        self.assertEqual(deck.check_words, words.ACCOUNT_WORDS['connection'])
        self.assertEqual((deck.step, deck.step_notes['1']['status'], deck.step_notes['1']['state']), ('1', 'read', 'connection'))
        self.assertTrue(deck.script_read)

    def test_a_check_that_found_a_fault_says_so_and_stays_without_asking_the_phone_service_more(self):
        for state in ('credentials', 'refused', 'unclear', 'unreachable', 'skipped'):
            deck = self.deck()
            self.type_credentials(deck)
            self.check_state = state
            self.fake.requests.clear()
            with self.subTest(state):
                deck.action_continue()
                self.assertEqual((deck.step, deck.check_words, deck.step_notes['1']['status']),
                                 ('1', words.ACCOUNT_WORDS[state], 'failed'))
                self.assertFalse(deck.script_read)
                self.assertFalse(self.fake.requests, 'Nothing more is read once the account itself is in doubt.')

    def test_an_account_that_works_and_already_sends_calls_here_needs_no_tick(self):
        for state in ('ok', 'address'):
            deck = self.deck()
            self.type_credentials(deck)
            self.fake.scripts[0]['url'] = '%s/connect_apidaze/xml/%d/%s' % (PUBLIC, deck.config_id.id, 'a' * 43)
            self.already_has(deck, 'a' * 43)
            self.check_state = state
            with self.subTest(state):
                deck.action_continue()
                self.assertEqual((deck.step, deck.check_words), ('2', words.ACCOUNT_WORDS[state]))
                self.assertFalse(self.fake.sent('PUT'))

    def test_the_tick_is_asked_for_only_when_the_address_is_not_ours(self):
        deck = self.deck()
        self.type_credentials(deck)
        arch = self.env.ref('connect_apidaze.view_apidaze_onboarding_form').arch
        self.assertRegex(arch, r'<button name="action_connect_script"[^>]*string="Connect"[^>]*'
                               r'invisible="not script_read or callback_ready or not confirm_replace"')
        self.assertIn('invisible="not older_address or not callback_ready"', arch)
        deck.action_continue()
        self.assertEqual(deck.step, '1')
        self.assertTrue(deck.script_read and not deck.callback_ready)
        self.assertIn('/connect_apidaze/xml/', self.fake.scripts[0]['url'])

    def test_the_numbers_are_read_when_step_one_is_done_so_step_two_has_them(self):
        deck = self.deck()
        self.type_credentials(deck)
        deck.action_continue()
        self.assertFalse(deck.config_id._number_rows(), 'Not done yet, so nothing was read.')
        deck.write({'confirm_replace': True})
        deck.action_connect_script()
        self.assertEqual(deck.config_id._number_rows().e164, LISTED)
        deck.action_continue()
        self.assertEqual(deck.step, '2')

    # Connecting: read, show, confirm, change, read back.
    def test_nothing_is_put_without_confirmation(self):
        deck = self.deck()
        self.type_credentials(deck)
        with self.assertRaisesRegex(UserError, 'Press Continue first'):
            deck.action_connect_script()
        deck.write({'confirm_replace': True})
        with self.assertRaisesRegex(UserError, 'Press Continue first'):
            deck.action_connect_script()
        self.check_state = 'connection'
        deck.action_continue()
        self.assertFalse(deck.confirm_replace)
        with self.assertRaisesRegex(UserError, 'Tick the box'):
            deck.action_connect_script()
        self.assertFalse(self.fake.sent('PUT'))
        deck.action_continue()
        self.assertEqual(deck.step, '1', 'Not connected yet, so the step is not left.')

    def test_sms_url_is_resent_as_it_was_read(self):
        deck = self.deck()
        self.type_credentials(deck)
        self.connect(deck)
        put = self.fake.sent('PUT')
        self.assertEqual(len(put), 1)
        self.assertEqual(put[0].path, 'externalscripts/1')
        self.assertEqual(set(put[0].body), {'url', 'sms_url'})
        self.assertEqual(put[0].body['sms_url'], SMS_URL)
        self.assertEqual(self.fake.scripts[0]['sms_url'], SMS_URL)

    def test_an_empty_sms_url_is_resent_empty(self):
        for value in (None, ''):
            deck = self.deck()
            self.type_credentials(deck)
            with self.subTest(value=value):
                self.fake.scripts[0].update(url='https://elsewhere.invalid/run', sms_url=value)
                self.fake.requests.clear()
                self.connect(deck)
                self.assertEqual(self.fake.sent('PUT')[0].body['sms_url'], value)

    def test_a_read_that_hides_the_texting_address_refuses(self):
        del self.fake.scripts[0]['sms_url']
        deck = self.deck()
        self.type_credentials(deck)
        deck.action_continue()
        self.assertEqual(deck.step, '1')
        self.assertIn('does not recognize', deck.check_words)
        self.assertFalse(self.fake.sent('PUT'))

    def test_a_script_that_changed_since_it_was_shown_is_not_replaced(self):
        deck = self.deck()
        self.type_credentials(deck)
        deck.action_continue()
        deck.write({'confirm_replace': True})
        self.fake.scripts[0]['url'] = 'https://elsewhere.invalid/changed'
        with self.assertRaisesRegex(UserError, 'changed after you read it'):
            deck.action_connect_script()
        self.assertFalse(self.fake.sent('PUT'))
        self.assertFalse(deck.config_id.callback_hash)

    def test_the_address_is_shown_once_and_only_its_hash_is_kept(self):
        deck = self.deck()
        self.type_credentials(deck)
        deck.action_continue()
        deck.write({'confirm_replace': True})
        answer = deck.action_connect_script()
        url = self.fake.sent('PUT')[0].body['url']
        config = deck.config_id
        self.assertTrue(url.startswith('%s/connect_apidaze/xml/%d/' % (PUBLIC, config.id)))
        bearer = url.rsplit('/', 1)[-1]
        self.assertTrue(policy.token(bearer))
        self.assertIn(url, answer['params']['message'])
        self.assertIn('shown only this once', answer['params']['message'])
        self.assertEqual(answer['params']['next']['res_id'], deck.id)
        self.assertEqual(config.callback_hash, digest(bearer))
        self.assertTrue(config.callback_ready)
        self.assertNotIn(bearer, self.stored(deck))
        self.assertNotIn(bearer, deck.summary)
        self.env.cr.execute('SELECT row_to_json(t)::text FROM connect_apidaze_config t WHERE id = %s', [config.id])
        self.assertNotIn(bearer, self.env.cr.fetchone()[0])
        self.assertFalse(self.parameters.search_count([('value', 'like', bearer)]))
        # Going on shows the address with the bearer hidden, and offers it no more.
        deck.action_continue()
        self.assertNotIn(bearer, json.dumps(deck.step_notes))

    def test_connecting_checks_the_account_again_by_itself(self):
        deck = self.deck()
        self.type_credentials(deck)
        self.connect(deck)
        self.assertEqual(len(self.checks), 2)
        self.assertEqual((deck.step_notes['1']['status'], deck.step), ('checked', '1'))
        self.assertEqual(deck.check_words, words.ACCOUNT_WORDS['ok'])

    def test_what_is_shown_of_another_services_addresses_hides_secrets(self):
        deck = self.deck()
        self.type_credentials(deck)
        self.fake.scripts[0].update(
            url='https://user:pass@voice.invalid/run/%s?token=hunter2' % ('z' * 43),
            sms_url='https://texts.invalid/in?key=sms-secret')
        deck.action_continue()
        self.assertEqual(deck.script_shown, 'https://voice.invalid/run/[hidden]?[hidden]')
        self.assertEqual(deck.sms_shown, 'https://texts.invalid/in?[hidden]')
        for secret in ('hunter2', 'pass', 'z' * 43, 'sms-secret'):
            self.assertNotIn(secret, self.stored(deck))

    def test_a_put_that_fails_keeps_what_there_was(self):
        deck = self.deck()
        self.type_credentials(deck)
        deck.action_continue()
        deck.write({'confirm_replace': True})
        self.fake.script_put_fails = True
        with self.assertRaisesRegex(UserError, 'could not confirm'):
            deck.action_connect_script()
        self.assertFalse(deck.config_id.callback_hash or deck.config_id.callback_ready)

    def test_a_put_the_phone_service_ignores_is_not_connected(self):
        deck = self.deck()
        self.type_credentials(deck)
        deck.action_continue()
        deck.write({'confirm_replace': True})
        self.fake.script_put_ignored = True
        self.check_state = 'connection'
        deck.action_connect_script()
        self.assertTrue(deck.config_id.callback_hash)
        self.assertFalse(deck.config_id.callback_ready)
        self.assertEqual(deck.step_notes['1']['status'], 'read')
        deck.action_continue()
        self.assertEqual(deck.step, '1')

    def test_no_read_back_is_not_connected_until_a_later_check(self):
        deck = self.deck()
        self.type_credentials(deck)
        deck.action_continue()
        deck.write({'confirm_replace': True})
        self.fake.script_read_fails_after_put = True
        deck.action_connect_script()
        self.assertFalse(deck.config_id.callback_ready)
        self.assertEqual(deck.step_notes['1']['status'], 'unconfirmed')
        self.fake.script_read_fails_after_put = False
        deck.action_continue()
        self.assertEqual(deck.step, '2')
        self.assertTrue(deck.config_id.callback_ready)

    def test_our_bearer_on_someone_elses_address_is_not_connected(self):
        deck = self.deck()
        self.type_credentials(deck)
        config = deck.config_id
        bearer = 'a' * 43
        self.already_has(deck, bearer)
        for url in ('https://elsewhere.invalid/connect_apidaze/xml/%d/%s' % (config.id, bearer),
                    '%s/connect_apidaze/xml/%d/%s' % (PUBLIC, config.id + 1, bearer),
                    '%s/connect_apidaze/xml/%d/%s?x=1' % (PUBLIC, config.id, bearer),
                    None):
            with self.subTest(url=url):
                self.fake.scripts[0]['url'] = url
                deck.action_continue()
                self.assertEqual(deck.step, '1')
                self.assertFalse(config.callback_ready)

    def test_connecting_again_retires_the_old_address_and_asks_for_the_tick_again(self):
        deck = self.deck()
        self.type_credentials(deck)
        self.connect(deck)
        first = deck.config_id.callback_hash
        self.assertEqual(deck.step, '1')
        with self.assertRaisesRegex(UserError, 'Tick the box'):
            deck.action_connect_script()
        deck.write({'confirm_replace': True})
        deck.action_connect_script()
        self.assertNotEqual(deck.config_id.callback_hash, first)
        self.assertTrue(deck.config_id.callback_ready)
        self.assertEqual(len(self.fake.sent('PUT')), 2)

    def test_not_while_calls_are_open(self):
        deck = self.deck()
        self.type_credentials(deck)
        deck.action_continue()
        deck.write({'confirm_replace': True})
        with patch.object(type(deck.config_id), '_has_open_intents', return_value=True):
            with self.assertRaisesRegex(UserError, 'still open'):
                deck.action_connect_script()
        self.assertFalse(self.fake.sent('PUT'))

    # Moving the address.
    def connected_then_moved(self):
        """A connected plan at step 1, then given a callback address of its own: (deck, the bearer in use)."""
        deck = self.deck()
        self.type_credentials(deck)
        self.connect(deck)
        bearer = self.fake.sent('PUT')[0].body['url'].rsplit('/', 1)[-1]
        self.parameters.set_param(CALLBACK_URL % 'apidaze', MOVED)
        self.check_state = 'address'
        return deck, bearer

    def read_then_tick(self, deck):
        deck.action_continue()
        deck.write({'confirm_replace': True})

    def held_hashes(self, config):
        return config.sudo().callback_hash, config.sudo().script_readback_hash

    def test_reading_an_older_address_leaves_the_line_up(self):
        """Calls still arrive at the older address, so looking at it changes nothing and offers the move."""
        deck, _bearer = self.connected_then_moved()
        config = deck.config_id
        before = self.held_hashes(config)
        deck.action_continue()
        self.assertTrue(config.callback_ready)
        self.assertEqual(self.held_hashes(config), before)
        self.assertEqual((deck.step, deck.older_address), ('1', True))
        self.assertEqual(len(self.fake.sent('PUT')), 1)

    def test_moving_the_address_keeps_the_bearer(self):
        """Both addresses carry one bearer, so the line stays ready before, during and after the move."""
        deck, bearer = self.connected_then_moved()
        config = deck.config_id
        self.read_then_tick(deck)
        self.assertTrue(config.callback_ready)
        self.check_state = 'ok'
        deck.action_connect_script()
        self.assertEqual(self.fake.sent('PUT')[-1].body, {
            'url': '%s/connect_apidaze/xml/%d/%s' % (MOVED, config.id, bearer), 'sms_url': SMS_URL})
        self.assertEqual(config.callback_hash, digest(bearer))
        self.assertTrue(config.callback_ready)
        self.assertFalse(deck.older_address)

    def test_a_move_that_cannot_be_confirmed_keeps_the_line(self):
        deck, _bearer = self.connected_then_moved()
        config = deck.config_id
        before = self.held_hashes(config)
        self.read_then_tick(deck)
        self.fake.script_put_fails = True
        with self.assertRaisesRegex(UserError, 'the old address or the new one'):
            deck.action_connect_script()
        self.assertEqual(self.held_hashes(config), before)
        self.assertTrue(config.callback_ready)

    def test_a_move_the_phone_service_ignores_leaves_the_line_ready_at_the_older_address(self):
        deck, bearer = self.connected_then_moved()
        config = deck.config_id
        self.read_then_tick(deck)
        self.fake.script_put_ignored = True
        deck.action_connect_script()
        self.assertTrue(config.callback_ready)
        self.assertEqual(config.callback_hash, digest(bearer))
        self.assertEqual(config._read_account()[0], 'address')
        self.assertEqual((deck.step, deck.older_address), ('1', True))

    def test_the_address_does_not_move_while_calls_are_open(self):
        deck, _bearer = self.connected_then_moved()
        self.read_then_tick(deck)
        with patch.object(type(deck.config_id), '_has_open_intents', return_value=True):
            with self.assertRaisesRegex(UserError, 'still open'):
                deck.action_connect_script()
        self.assertEqual(len(self.fake.sent('PUT')), 1)

    def test_the_address_must_be_https(self):
        deck = self.deck()
        self.type_credentials(deck)
        deck.action_continue()
        deck.write({'confirm_replace': True})
        self.parameters.set_param('connect.api_url', 'http://odoo.invalid')
        with self.assertRaisesRegex(UserError, 'https'):
            deck.action_connect_script()
        self.assertFalse(self.fake.sent('PUT'))

    def test_the_callback_address_setting_takes_a_plain_https_address_only(self):
        """A wrong shape is refused in words, and an empty value is accepted."""
        Settings = self.env['res.config.settings']
        for value in ('http://voice.invalid', 'https://voice.invalid/path', 'https://localhost'):
            with self.subTest(value=value), self.assertRaisesRegex(ValidationError, 'callback address'):
                Settings.create({'apidaze_callback_url': value})
        for value in (False, 'https://voice.invalid'):
            self.assertEqual(Settings.create({'apidaze_callback_url': value}).apidaze_callback_url, value)

    def test_the_phone_service_says_nothing_useful_in_words(self):
        for scripts, said in (([], 'Ask your provider to finish'),
                              ([{'id': 1, 'url': 'x', 'sms_url': 'y'}, {'id': 2, 'url': 'x', 'sms_url': 'y'}],
                               'more than one'),
                              ({'scripts': []}, 'does not recognize'),
                              ([{'id': True, 'url': 'x', 'sms_url': 'y'}], 'does not recognize')):
            deck = self.deck()
            self.type_credentials(deck)
            self.fake.scripts = scripts
            with self.subTest(scripts=scripts):
                deck.action_continue()
                self.assertEqual(deck.step, '1')
                self.assertIn(said, deck.check_words)

    def test_a_copy_does_not_ask_the_phone_service(self):
        deck = self.at(2)
        count = len(self.fake.requests)
        self.parameters.set_param('database.is_neutralized', 'True')
        with self.assertRaisesRegex(UserError, 'copy'):
            deck.config_id._read_script()
        self.assertEqual(len(self.fake.requests), count)

    # callback_ready
    def test_nobody_can_set_connected_by_hand(self):
        deck = self.deck()
        self.type_credentials(deck)
        config = deck.config_id
        with self.assertRaisesRegex(ValidationError, 'reading the address back'):
            config.write({'callback_ready': True})
        with self.assertRaisesRegex(ValidationError, 'reading the address back'):
            self.env['connect.apidaze.config'].create({
                'name': 'By hand', 'tool_id': config.tool_id.id, 'company_id': config.company_id.id,
                'callback_ready': True})
        made = self.env['connect.apidaze.config'].with_context(default_callback_ready=True).create({
            'name': 'By context',
            'tool_id': self.env['connect.tool'].create({'name': 'By context', 'adapter': 'apidaze',
                                                        'company_id': self.env.company.id}).id,
            'company_id': self.env.company.id})
        self.assertFalse(made.callback_ready)

    def test_connected_follows_the_hash(self):
        deck = self.deck()
        self.type_credentials(deck)
        config = deck.config_id.sudo()
        self.assertFalse(config.callback_ready)
        config.write({'callback_hash': 'a' * 64})
        self.assertFalse(config.callback_ready)
        config.write({'script_readback_hash': 'a' * 64})
        self.assertTrue(config.callback_ready)
        config.write({'callback_hash': 'b' * 64})
        self.assertFalse(config.callback_ready)
        config.write({'callback_hash': False, 'script_readback_hash': False})
        self.assertFalse(config.callback_ready)

    def test_a_copy_of_the_database_forgets_what_it_read(self):
        deck = self.at(2)
        config = deck.config_id
        self.assertTrue(config.callback_ready)
        self.env.flush_all()
        with file_open('connect_apidaze/data/neutralize.sql') as sql:
            self.env.cr.execute(sql.read())
        self.env.invalidate_all()
        self.assertFalse(config.script_readback_hash or config.callback_hash or config.callback_ready)

    # Step 2: the line
    def test_step_two_offers_only_listed_numbers(self):
        deck = self.at(2)
        arch = self.env.ref('connect_apidaze.view_apidaze_onboarding_form').arch
        self.assertIn("('listed', '=', True)", arch)
        with self.assertRaisesRegex(UserError, 'Choose the caller ID'):
            deck.action_continue()
        row = deck.config_id._number_rows()
        self.assertEqual(row.e164, LISTED)
        deck.write({'caller_number_id': row.id})
        self.env['connect.apidaze.number']._apply_listed(deck.config_id, ['+12025550198'])
        deck._store({'binding': deck._fingerprint()})
        with self.assertRaisesRegex(UserError, 'not on this plan now'):
            deck.action_continue()
        self.assertEqual(deck.step, '2')

    def test_check_again_only_reads_and_does_not_rewind(self):
        deck = self.at(2)
        self.fake.requests.clear()
        answer = deck.action_read_numbers()
        self.assertEqual(answer['params']['next']['res_id'], deck.id)
        self.assertEqual({(request.method, request.path) for request in self.fake.requests}, {('GET', 'numbers')})
        self.assertEqual(deck.step, '2')
        self.fake.numbers = [{'number': '12025550177', 'application': 'synthetic'}]
        deck.action_read_numbers()
        self.assertEqual(deck.step, '2', 'Reading again keeps the setup where it was.')
        self.assertEqual(deck.config_id._number_rows().filtered('listed').e164, '+12025550177')

    def test_the_line_is_written_down_by_its_last_four_digits(self):
        deck = self.at(2)
        deck.write({'caller_number_id': deck.config_id._number_rows().id})
        deck.action_continue()
        self.assertEqual(deck.step_notes['2']['note'], 'People see •••• 0199 when you call.')

    # Step 3: the SIP phone
    def test_a_sip_address_is_asked_for_in_words_and_a_bad_one_is_refused_in_words(self):
        deck = self.at(3)
        with self.assertRaisesRegex(UserError, 'Enter the SIP address'):
            deck.action_continue()
        for bad in ('agent', 'agent@', '@host.invalid', 'agent@host.invalid;transport=tls', 'agent@@host.invalid',
                    '+12025555073', 'a<b>@host.invalid'):
            deck.write({'sip_address': bad})
            with self.subTest(bad), self.assertRaisesRegex(UserError, 'like name@domain'):
                deck.action_continue()
        self.assertFalse(self.endpoints())
        self.assertEqual(deck.step, '3')

    def test_continue_writes_an_unapproved_sip_phone_and_says_which_one_rings_first(self):
        deck = self.at(3)
        deck.write({'sip_address': ' SIP:agent5073@SIP.Connect.Invalid '})
        deck.action_continue()
        endpoint = self.endpoints()
        self.assertEqual((endpoint.user_id, endpoint.config_id, endpoint.identity, endpoint.caller_id,
                          endpoint.endpoint_type), (self.admin, deck.config_id, SIP, LISTED, 'sipaccount'))
        self.assertFalse(endpoint.approved)
        self.assertEqual((deck.step, deck.endpoint_id), ('4', endpoint))
        self.assertEqual(deck.step_notes['3']['note'], words.PHONE_SET % {'phone': SIP})
        self.assertTrue(deck._fresh(), 'The deck writing the endpoint is not a change made elsewhere.')

    def test_no_phone_is_approved_before_the_last_step(self):
        deck = self.at(4)
        self.assertFalse(self.endpoints().approved)
        self.assertFalse(deck.config_id.dial_enabled)

    def test_one_address_can_be_a_phone_only_once_on_a_plan_whatever_its_case(self):
        deck = self.at(4)
        deck.action_finish()
        second = new_test_user(self.env, login='apidaze_deck_second_seat',
                               groups='base.group_user,base.group_system,connect.group_user')
        again = self.env['connect.apidaze.onboarding'].with_user(second).create(
            {'config_id': deck.config_id.id, 'entered_by': 'customer'})
        again.action_continue()
        again.write({'caller_number_id': again.config_id._number_rows().id})
        again.action_continue()
        again.write({'sip_address': SIP.upper()})
        again.action_continue()
        with self.assertRaisesRegex(ValidationError, words.SEAT_TAKEN):
            again.action_finish()

    def test_a_typed_address_keeps_its_user_part_and_lowers_only_the_domain(self):
        self.assertEqual(clean_sip_address(' sip:Seat5073@SIP.Connect.Invalid '), 'Seat5073@sip.connect.invalid')

    def test_a_different_address_on_a_phone_with_no_call_changes_it_in_place(self):
        deck = self.at(4)
        endpoint = self.endpoints()
        self.assertFalse(self.env['connect.apidaze.intent'].sudo().search_count([('endpoint_id', '=', endpoint.id)]))
        deck.action_back()
        deck.write({'sip_address': OTHER_SIP})
        deck.action_continue()
        self.assertEqual(self.endpoints(), endpoint)
        self.assertEqual((endpoint.identity, endpoint.approved, deck.step), (OTHER_SIP, False, '4'))

    def test_a_different_address_after_a_call_is_a_new_phone_and_the_old_one_is_archived(self):
        deck = self.at(4)
        old = self.endpoints()
        record_call(self.env, old)
        deck.action_back()
        deck.write({'sip_address': OTHER_SIP})
        deck.action_continue()
        new = self.endpoints() - old
        self.assertEqual((new.identity, new.active, new.approved), (OTHER_SIP, True, False))
        self.assertEqual((old.identity, old.active, old.approved), (SIP, False, False))
        self.assertEqual(deck.endpoint_id, new)
        # What the old one placed still binds to it, so it can still be closed.
        deck.config_id._authorize_custody(old, self.admin, cleanup=True)

    def test_a_different_caller_id_after_a_call_is_a_new_phone_too(self):
        deck = self.at(4)
        old = self.endpoints()
        record_call(self.env, old)
        deck.action_back()
        deck.action_back()
        self.env['connect.apidaze.number']._apply_listed(deck.config_id, [LISTED, '+12025550198'])
        deck._store({'binding': deck._fingerprint()})
        deck.write({'caller_number_id': deck.config_id._number_rows().filtered(lambda row: row.e164 == '+12025550198').id})
        deck.action_continue()
        deck.write({'sip_address': SIP})
        deck.action_continue()
        new = self.endpoints() - old
        self.assertEqual((new.caller_id, new.identity, old.active), ('+12025550198', SIP, False))

    # Step 4: turning calling on
    def test_step_four_turns_calling_on_with_nothing_to_wait_for(self):
        deck = self.at(4)
        self.assertFalse(deck.turn_on_words)
        arch = self.env.ref('connect_apidaze.view_apidaze_onboarding_form').arch
        self.assertRegex(arch, r'<button name="action_finish"[^>]*invisible="step != \'4\' or finished or turn_on_words"')
        self.assertNotIn('has checked', arch)

    def test_each_missing_gate_has_its_own_words(self):
        deck = self.at(4)
        self.assertFalse(deck.turn_on_words)
        self.check_state = 'credentials'
        deck.invalidate_recordset(['turn_on_words'])
        self.assertFalse(deck.turn_on_words, 'Showing the step reads what step 1 found and asks the carrier nothing.')
        found = deck.step_notes
        deck._store({'step_notes': dict(found, **{'1': dict(found['1'], state='credentials',
                                                           note=words.ACCOUNT_WORDS['credentials'])})})
        deck.invalidate_recordset(['turn_on_words'])
        self.assertEqual(deck.turn_on_words, words.TURN_ON_WORDS['account'] % {'words': words.ACCOUNT_WORDS['credentials']})
        deck._store({'step_notes': found})
        deck.invalidate_recordset(['turn_on_words'])
        with self.assertRaisesRegex(UserError, re.escape(words.ACCOUNT_WORDS['credentials'])):
            deck.action_finish()
        self.check_state = 'ok'
        self.endpoints().sudo().write({'active': False})
        # The phone is part of what the deck is bound to; this window has seen the change.
        deck._store({'binding': deck._fingerprint()})
        deck.invalidate_recordset(['turn_on_words'])
        self.assertEqual(deck.turn_on_words, words.TURN_ON_WORDS['phone'])
        with self.assertRaisesRegex(UserError, re.escape(words.TURN_ON_WORDS['phone'])):
            deck.action_finish()
        self.assertFalse(deck.config_id.dial_enabled or self.endpoints().approved)

    def test_the_last_step_turns_calling_on_and_approves_the_phone(self):
        deck = self.at(4)
        self.assertFalse(deck.turn_on_words)
        deck.action_finish()
        config, endpoint = deck.config_id, self.endpoints()
        self.assertTrue(config.dial_enabled and config.enabled and deck.finished)
        self.assertTrue(endpoint.approved)
        self.assertTrue(config._dialing_on())
        # What was typed for the phone is gone.
        self.assertFalse(deck.sip_address)
        self.assertIn('Calling is on', deck.summary)

    def test_it_will_not_turn_on_when_the_connection_was_lost(self):
        deck = self.at(4)
        deck.config_id.sudo().write({'script_readback_hash': False})
        deck._store({'binding': deck._fingerprint()})
        with self.assertRaisesRegex(UserError, 'not connected'):
            deck.action_finish()
        self.assertFalse(deck.config_id.dial_enabled)

    def test_no_other_way_on(self):
        config = self.at(2).config_id
        with self.assertRaises(ValidationError):
            config.write({'dial_enabled': True})
        with self.assertRaises(ValidationError):
            config.with_context(connect_apidaze_deck_finish=True).write({'dial_enabled': True})

    def test_finish_is_only_at_the_last_step(self):
        deck = self.at(3)
        with self.assertRaisesRegex(UserError, 'not available'):
            deck.action_finish()
        self.assertFalse(deck.config_id.dial_enabled)

    def test_calling_can_be_turned_off_by_an_administrator(self):
        deck = self.at(4)
        deck.action_finish()
        config = deck.config_id
        other = new_test_user(self.env, login='apidaze_deck_off', groups='base.group_user,base.group_erp_manager')
        with self.assertRaises(AccessError):
            config.with_user(other).action_turn_off_calling()
        with self.assertRaisesRegex(AccessError, 'Only a system administrator'):
            config.with_user(other).sudo().action_turn_off_calling()
        self.assertTrue(config.dial_enabled)
        config.action_turn_off_calling()
        self.assertFalse(config.dial_enabled or config._dialing_on())

    # Going back and going stale
    def test_back_forgets_the_step_left_and_the_one_returned_to(self):
        deck = self.at(3)
        deck.write({'sip_address': SIP})
        deck.action_continue()
        self.assertIn('3', deck.step_notes)
        deck.action_back()
        self.assertEqual(deck.step, '3')
        self.assertNotIn('3', deck.step_notes)
        deck.action_back()
        self.assertEqual(deck.step, '2')
        self.assertNotIn('2', deck.step_notes)
        self.assertFalse(deck.endpoint_id, 'The phone being added is not this window\'s once it is back at the line.')

    def test_a_change_elsewhere_sends_setup_back_to_the_start_and_says_so(self):
        deck = self.at(2)
        deck.config_id.sudo().write({'callback_hash': 'c' * 64})
        deck.action_read_numbers()
        self.assertEqual(deck.step, '1')
        self.assertIn('went back to the start', deck.notice)
        self.assertFalse(deck.step_notes)

    def test_choosing_another_plan_starts_over(self):
        deck = self.at(3)
        deck.write({'plan_name': 'Another'})
        self.assertEqual(deck.step, '1')

    def test_a_phone_is_bound_as_a_keyed_digest(self):
        deck = self.at(4)
        binding = deck._fingerprint()
        self.assertEqual(deck.binding, binding)
        # The address is in it only through this database's key, so another key gives another binding.
        self.parameters.set_param('database.secret', 'k' * 43)
        self.assertNotEqual(deck._fingerprint(), binding)
        self.assertNotIn(digest(SIP), self.stored(deck))
        self.assertNotIn(SIP, deck.binding)

    def test_notes_and_evidence_hold_no_whole_number(self):
        deck = self.at(4)
        deck.action_finish()
        text = json.dumps(deck.step_notes) + (deck.summary or '')
        self.assertFalse(whole_numbers(text), text)
        url = self.fake.sent('PUT')[0].body['url']
        for secret in (KEY, SECRET, url, url.rsplit('/', 1)[-1], 'synthetic-sms-key', LISTED):
            self.assertNotIn(secret, text)
        self.assertIn(SIP, text, 'The SIP address of the phone added is the one thing a note says whole.')

    # How you answer
    def sip_seat(self, approved):
        return self.env['connect.apidaze.endpoint'].create({
            'config_id': self.deck_config().id, 'user_id': self.admin.id, 'endpoint_type': 'sipaccount',
            'identity': SIP, 'caller_id': LISTED, 'approved': approved})

    def deck_config(self):
        return self.env['connect.apidaze.config'].search([('name', '=', 'Deck plan')])

    def test_the_deck_offers_a_sip_phone_and_nothing_else(self):
        arch = self.env.ref('connect_apidaze.view_apidaze_onboarding_form').arch
        self.assertNotIn('seat_kind', arch)
        self.assertNotIn('waits_words', arch)
        self.assertNotIn('seat_kind', self.Deck._fields)
        self.assertEqual(dict(self.Deck._fields['step'].selection)['3'], '3 · Your SIP phone')

    def test_finishing_approves_the_phone_and_switches_off_any_other_seat_of_the_person(self):
        deck = self.deck()
        self.type_credentials(deck)
        self.connect(deck)
        deck.action_continue()
        browser = shell_endpoints(self.env).create({
            'config_id': self.deck_config().id, 'user_id': self.admin.id, 'endpoint_type': 'browser',
            'identity': 'x', 'caller_id': LISTED, 'approved': True})
        deck._store({'binding': deck._fingerprint()})
        deck.write({'caller_number_id': deck.config_id._number_rows().id})
        deck.action_continue()
        deck.write({'sip_address': SIP})
        deck.action_continue()
        endpoint = self.endpoints().filtered(lambda row: row.endpoint_type == 'sipaccount')
        self.assertTrue(browser.approved and not endpoint.approved)
        deck.action_finish()
        self.assertTrue(endpoint.approved)
        self.assertFalse(browser.approved)
        self.assertTrue(deck.config_id.dial_enabled and deck.finished)

    # What a person reads
    def test_the_words_scan(self):
        found = {}
        for name in ('view_apidaze_onboarding_form', 'view_apidaze_person_onboarding_form',
                     'res_config_settings_view_form_connect_apidaze', 'view_connect_apidaze_config_form'):
            view = (self.env.ref('connect_apidaze.' + name))
            found[name] = forbidden_in(visible_text(self.env[view.model].get_view(view.id)['arch']
                                                    if view.model != 'res.config.settings' else view.arch))
        strings = [value for name, value in vars(words).items() if name.isupper() and isinstance(value, str)]
        strings += [text for name, value in vars(words).items() if name.isupper() and isinstance(value, dict)
                    for text in value.values()]
        found['tools/words.py'] = forbidden_in('\n'.join(strings))
        self.assertEqual({name: bad for name, bad in found.items() if bad}, {})

    def test_the_words_scan_finds_what_it_looks_for(self):
        self.assertEqual(forbidden_in('This proof of a carrier, an Evidence file and a P1 call.'),
                         ['P1', 'carrier', 'evidence', 'proof'])
        self.assertEqual(forbidden_in('Three-digit codes are fine, and so is Proofreading.'), [])

    def test_the_handoff_words_are_plain(self):
        arch = self.env.ref('connect_apidaze.view_apidaze_onboarding_form').arch
        self.assertIn('Only you or your provider type these', arch)
        for word in ('RouteDIDToApp', 'SOAP', 'DID', 'bearer', 'webhook', 'E.164', 'custody', 'carrier', 'REST'):
            self.assertNotIn(word, arch)

    # The client
    def test_the_put_refuses_a_path_it_did_not_read(self):
        client = Client('synthetic-app', 'synthetic-secret')
        for script_id in ('../numbers', 'a/b', True, ''):
            with self.subTest(script_id=script_id), self.assertRaises(ProviderError):
                client.update_external_script(script_id, PUBLIC, None)
        with self.assertRaises(ProviderError):
            client.update_external_script(1, 'http://odoo.invalid', None)
        self.assertFalse(self.fake.requests)
