"""The account check: what one read finds, in words, and what it never does.

The fake carrier answers the three reads, and a test changes one answer at a time. The check writes
nothing and turns nothing off, and nothing here asks the carrier's own connection test.
"""
import re
from unittest.mock import patch

from odoo.addons.connect.tools.callback_url import CALLBACK_URL
from odoo.exceptions import AccessError
from odoo.tests import new_test_user, tagged

from ..models.config import ACCOUNT_PASSING, ROUTE
from ..tools import words
from .call_case import CallCase
from .fixtures import BEARER

HOST = 'https://connect.invalid'
STATES = ('ok', 'attention', 'address', 'credentials', 'connection', 'refused', 'unreachable', 'unclear', 'skipped')


@tagged('post_install', '-at_install')
class TestAccountCheck(CallCase):
    stand_in_for_the_account = False

    def setUp(self):
        super().setUp()
        # The application's address is connect.api_url when set, so both name this host.
        for key in ('web.base.url', 'connect.api_url'):
            self.env['ir.config_parameter'].sudo().set_param(key, HOST)
        self.fake = self.carrier()
        self.points_here()

    def points_here(self, host=HOST, bearer=BEARER):
        """The carrier holds this plan's route and bearer, on this host unless another is given."""
        self.fake.scripts[0]['url'] = host + ROUTE % self.config.id + bearer

    def check(self):
        found = self.config._check_account()
        self.config.invalidate_recordset()
        return found

    def admin(self):
        """An active system administrator: the superuser the tests run as is neither active nor a person."""
        return new_test_user(self.env, login='account_check_admin',
                             groups='base.group_user,connect.group_user,base.group_system')

    def paths(self):
        return [request.path for request in self.fake.requests]

    def snapshot(self):
        self.env.flush_all()
        self.env.cr.execute('SELECT row_to_json(t)::text FROM connect_apidaze_config t WHERE id = %s', [self.config.id])
        return self.env.cr.fetchone()[0]

    # What a check finds
    def test_an_account_that_works_says_so_after_three_reads_and_none_of_the_carriers_own_test(self):
        self.assertEqual(self.check(), ('ok', words.ACCOUNT_WORDS['ok']))
        self.assertEqual(self.paths(), ['validates', 'numbers', 'externalscripts'])
        self.assertTrue(self.config.dial_enabled)

    def test_the_check_names_the_address_the_carrier_holds_and_never_the_bearer(self):
        base = HOST + ROUTE % self.config.id
        self.assertEqual(self.config._read_account(), ('ok', words.ACCOUNT_WORDS['ok'], base))
        self.points_here(host='https://old.invalid')
        state, _sentence, held = self.config._read_account()
        self.assertEqual((state, held), ('address', 'https://old.invalid' + ROUTE % self.config.id))
        self.assertNotIn(BEARER, held)
        self.points_here(bearer='x' * 43)
        self.assertEqual(self.config._read_account()[::2], ('connection', ''))

    def test_no_numbers_yet_is_a_remark_and_not_a_fault(self):
        self.fake.numbers = []
        self.assertEqual(self.check(), ('attention', words.ACCOUNT_WORDS['attention']))

    def test_an_older_web_address_is_told_and_leaves_the_connection_alone(self):
        before = self.config.sudo().script_readback_hash
        self.points_here(host='https://old.invalid')
        self.assertEqual(self.check(), ('address', words.ACCOUNT_WORDS['address']))
        self.assertEqual(self.config.sudo().script_readback_hash, before)
        self.assertTrue(self.config.callback_ready)

    def test_the_public_address_moving_after_the_connection_was_made_is_an_address_and_not_a_lost_connection(self):
        self.assertEqual(self.check()[0], 'ok')
        self.env['ir.config_parameter'].sudo().set_param('connect.api_url', 'https://another.invalid')
        self.assertEqual(self.check()[0], 'address')
        self.assertTrue(self.config.callback_ready)

    def test_an_address_of_its_own_is_the_one_the_check_looks_for(self):
        """The callback address moves this line's script address alone, and connect.api_url is not written."""
        parameters = self.env['ir.config_parameter'].sudo()
        parameters.set_param(CALLBACK_URL % 'apidaze', 'https://voice.invalid')
        self.assertEqual(self.check(), ('address', words.ACCOUNT_WORDS['address']))
        self.points_here(host='https://voice.invalid')
        self.assertEqual(self.check(), ('ok', words.ACCOUNT_WORDS['ok']))
        self.assertEqual(parameters.get_param('connect.api_url'), HOST)

    def test_a_callback_address_that_is_not_https_gives_no_script_address(self):
        """A mistake in the address of its own gives none, and never the shared one."""
        self.env['ir.config_parameter'].sudo().set_param(CALLBACK_URL % 'apidaze', 'http://voice.invalid')
        self.assertEqual(self.config._script_base(), '')

    def test_a_lost_bearer_is_a_lost_connection_and_changes_nothing(self):
        before = self.snapshot()
        self.points_here(bearer='x' * 43)
        self.assertEqual(self.check(), ('connection', words.ACCOUNT_WORDS['connection']))
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.config.dial_enabled and self.config.callback_ready)

    def test_a_script_that_is_not_this_plans_route_and_a_plan_with_no_script_are_lost_connections(self):
        self.fake.scripts[0]['url'] = HOST + '/somewhere/else/' + BEARER
        self.assertEqual(self.check()[0], 'connection')
        self.fake.scripts = []
        self.assertEqual(self.check()[0], 'connection')

    def test_answers_that_changed_shape_are_unclear(self):
        self.fake.numbers = {'unexpected': True}
        self.assertEqual(self.check(), ('unclear', words.ACCOUNT_WORDS['unclear']))
        self.fake.numbers = [{'number': '13125550111'}]
        self.fake.scripts = [dict(self.fake.scripts[0]), dict(self.fake.scripts[0])]
        self.assertEqual(self.check()[0], 'unclear')

    # What each failed read is called
    def test_each_failed_read_maps_to_its_state_and_its_words(self):
        for path in ('validates', 'numbers', 'externalscripts'):
            for error, state in ((('unauthorized', 401), 'credentials'), (('http_error', 500), 'refused'),
                                 (('http_error', 503), 'refused'), (('unreachable',), 'unreachable'),
                                 (('unknown',), 'unclear'), (('absent', 404), 'unclear')):
                with self.subTest(path=path, error=error):
                    self.fake.account_errors = {path: error}
                    self.assertEqual(self.check(), (state, words.ACCOUNT_WORDS[state]))

    def test_a_server_error_is_not_called_unreachable(self):
        self.fake.account_errors = {'validates': ('http_error', 500)}
        state, sentence = self.check()
        self.assertEqual(state, 'refused')
        self.assertNotIn('could not reach', sentence.lower())
        self.fake.account_errors = {'validates': ('unreachable',)}
        self.assertIn('could not reach', self.check()[1].lower())

    def test_credentials_that_are_not_both_saved_skip_the_check_and_ask_nothing(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.apidaze.%s.secret' % self.config.customer_identity, False)
        self.assertEqual(self.check(), ('skipped', words.ACCOUNT_WORDS['skipped']))
        self.assertFalse(self.fake.requests)

    def test_what_a_check_may_turn_on_is_the_two_states_that_reach_this_database(self):
        self.assertEqual(ACCOUNT_PASSING, ('ok', 'address'))

    # What a check never does
    def test_no_failure_writes_a_field_or_turns_calling_off(self):
        before = self.snapshot()
        for path in ('validates', 'numbers', 'externalscripts'):
            for error in (('unauthorized', 401), ('http_error', 500), ('unreachable',), ('unknown',)):
                with self.subTest(path=path, error=error):
                    self.fake.account_errors = {path: error}
                    self.check()
                    self.assertEqual(self.snapshot(), before)
                    self.assertTrue(self.config.dial_enabled)
        self.assertNotIn('externalscripts/test', self.paths())

    def test_the_carriers_own_connection_test_answers_an_error_and_changes_nothing(self):
        self.assertEqual(self.check()[0], 'ok')
        self.assertEqual(self.config.action_check_account()['params']['type'], 'success')
        self.assertTrue(self.config.dial_enabled and self.config._dialing_on())
        self.assertNotIn('externalscripts/test', self.paths())

    # The button
    def test_the_button_says_what_was_found_and_only_an_administrator_presses_it(self):
        admin = self.config.with_user(self.admin())
        expected = {'ok': 'success', 'attention': 'warning', 'address': 'warning', 'skipped': 'warning',
                    'credentials': 'danger', 'connection': 'danger', 'refused': 'danger',
                    'unreachable': 'danger', 'unclear': 'danger'}
        for state, kind in expected.items():
            with self.subTest(state):
                result = self.button(admin, state)
                self.assertEqual((result['tag'], result['params']['type'], result['params']['message']),
                                 ('display_notification', kind, words.ACCOUNT_WORDS[state]))
        with self.assertRaisesRegex(AccessError, 'Only a system administrator'):
            self.config.with_user(self.user).action_check_account()
        self.assertEqual(set(expected), set(STATES))

    def button(self, config, state):
        with patch.object(type(self.config), '_check_account', lambda rec: (state, words.ACCOUNT_WORDS[state])):
            return config.action_check_account()

    def test_could_not_reach_is_said_only_for_a_connection_that_failed(self):
        said = [state for state, sentence in words.ACCOUNT_WORDS.items() if re.search('could not reach', sentence)]
        self.assertEqual(said, ['unreachable'])
