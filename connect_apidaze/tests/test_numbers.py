"""Numbers and caller ID, on the fake carrier."""
import inspect
from unittest.mock import patch
from xml.etree.ElementTree import fromstring

from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from ..tools import wire
from ..tools.client import Client, ProviderError
from ..tools.dial_policy import OWN_NUMBER
from ..tools.policy import digest, listed_numbers
from .call_case import CallCase
from .fake_carrier import ACCOUNT_READS
from .fixtures import CALLER, DESTINATION, OTHER_CONFIG_NUMBER, build_line, make_endpoint

ASSIGNED = '+13125550111'
OTHER = '+13125550122'
UNEXPECTED_SHAPES = {
    'nothing': None,
    'wrapped': {'numbers': [{'number': '13125550111'}]},
    'an error body': {'status': 'error', 'message': 'no such thing'},
    'bare strings': ['13125550111'],
    'another field': [{'did': '13125550111'}],
    'a number as a number': [{'number': 13125550111}],
    'too short': [{'number': '1312555'}],
    'not digits': [{'number': 'not-a-number'}],
    'leading zero': [{'number': '013125550111'}],
    'no country': [{'number': '3125550111'}],
    'punctuated': [{'number': '+1 (312) 555-0111'}],
    'one bad among good': [{'number': '13125550111'}, {'number': 'not-a-number'}],
}


@tagged('post_install', '-at_install')
class TestNumbers(CallCase):
    def setUp(self):
        super().setUp()
        self.Number = self.env['connect.apidaze.number']
        self.agent = self.user.connect_user

    def sync(self, body, config=None):
        carrier = self.carrier(numbers=body)
        answer = (config or self.config).action_sync_numbers()
        return carrier, answer

    def listed(self, *numbers, config=None):
        self.sync([{'number': value[1:]} for value in numbers], config)
        return self.rows(config)

    def rows(self, config=None):
        return self.Number.sudo().search([('config_id', '=', (config or self.config).id)])

    def assigned(self, value=ASSIGNED, user=None):
        row = self.listed(value)
        row.write({'user_ids': [(4, (user or self.user).id)]})
        return row

    def place_as(self, caller_id, destination=DESTINATION, key=None):
        settings = self.settings.with_context(connect_caller_id=caller_id)
        return settings._apidaze_place_call(destination, key or self.key)

    def other_company(self, members=()):
        """An application in another company, with credentials, and its own tool."""
        company = self.env['res.company'].create({'name': 'Other company'})
        for user in members:
            user.write({'company_ids': [(4, company.id)]})
        env = self.env(context=dict(self.env.context, allowed_company_ids=[company.id]))
        tool = env['connect.tool'].create({'name': 'Other plan', 'adapter': 'apidaze', 'company_id': company.id})
        config = env['connect.apidaze.config'].create({
            'name': 'Other plan', 'tool_id': tool.id, 'company_id': company.id,
            'application_hash': digest('other-app')})
        parameters = env['ir.config_parameter'].sudo()
        parameters.set_param('connect.apidaze.%s.api_key' % config.customer_identity, 'other-app')
        parameters.set_param('connect.apidaze.%s.secret' % config.customer_identity, 'other-secret')
        return company, config

    def second_application(self):
        """Another application in this company that this person also holds."""
        user = new_test_user(self.env, login='numbers_builder', groups='base.group_user,connect.group_user')
        config, _endpoint = build_line(self.env, user, bearer='c' * 43, api_key='second-app')
        return config

    # The sync
    def test_a_sync_fills_rows_with_one_get_and_nothing_else(self):
        carrier, answer = self.sync(ACCOUNT_READS['numbers'])
        row = self.rows()
        self.assertEqual(row.mapped('e164'), ['+' + OTHER_CONFIG_NUMBER])
        self.assertEqual((row.config_id, row.company_id, row.label, row.user_ids),
                         (self.config, self.config.company_id, False, self.env['res.users']))
        self.assertTrue(row.listed)
        self.assertEqual([(r.method, r.path, r.body) for r in carrier.requests], [('GET', 'numbers', None)])
        self.assertEqual(answer['params']['type'], 'success')
        self.assertIn('1 new', answer['params']['message'])

    def test_a_number_with_or_without_its_plus_is_the_same_number(self):
        self.assertEqual(listed_numbers([{'number': '13125550111'}, {'number': '+13125550111'}]), [ASSIGNED])

    def test_an_unexpected_shape_says_so_and_changes_nothing(self):
        row = self.assigned()
        before = row.read(['e164', 'listed', 'label', 'user_ids'])
        for name, body in UNEXPECTED_SHAPES.items():
            with self.subTest(name), self.assertRaises(UserError) as caught:
                self.sync(body)
            self.assertIn('does not recognize', caught.exception.args[0])
            self.assertIn('nothing was changed', caught.exception.args[0])
            self.assertEqual(self.rows(), row)
            self.env.invalidate_all()
            self.assertEqual(row.read(['e164', 'listed', 'label', 'user_ids']), before)

    def test_no_answer_says_so_and_changes_nothing(self):
        row = self.assigned()
        for mode in ('unreachable', 'non_json'):
            carrier = self.carrier(mode)
            with self.subTest(mode), self.assertRaises(UserError) as caught:
                self.config.action_sync_numbers()
            self.assertIn('could not read', caught.exception.args[0])
            self.assertNotIn('synthetic', caught.exception.args[0])
            self.assertEqual(carrier.sent('GET')[0].path, 'numbers')
        self.assertEqual(self.rows(), row)
        self.assertTrue(row.listed)

    def test_a_sync_with_no_credentials_says_so_without_asking(self):
        self.config._remove_credentials()
        carrier = self.carrier()
        with self.assertRaises(UserError) as caught:
            self.config.action_sync_numbers()
        self.assertIn('credentials unavailable', caught.exception.args[0])
        self.assertFalse(carrier.requests)

    def test_a_copy_does_not_ask_the_carrier(self):
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', 'True')
        carrier = self.carrier()
        with self.assertRaises(UserError) as caught:
            self.config.action_sync_numbers()
        self.assertIn('copy', caught.exception.args[0])
        self.assertFalse(carrier.requests)

    def test_an_empty_answer_changes_nothing_and_says_so(self):
        row = self.assigned()
        _carrier, answer = self.sync([])
        self.assertEqual(answer['params']['type'], 'warning')
        self.assertIn('nothing was changed', answer['params']['message'])
        self.assertTrue(row.listed)

    def test_a_second_sync_keeps_the_label_and_the_people(self):
        row = self.assigned()
        row.label = 'Sales'
        rows = self.listed(ASSIGNED, OTHER)
        self.assertEqual(len(rows), 2)
        self.assertEqual((row.label, row.user_ids), ('Sales', self.user))

    def test_a_number_no_longer_listed_stays_and_cannot_be_used_until_it_returns(self):
        row = self.assigned()
        self.assertIn(ASSIGNED, self.agent._apidaze_caller_ids(self.config))
        self.carrier(numbers=[{'number': OTHER[1:]}])
        answer = self.config.action_sync_numbers()
        self.assertEqual(answer['params']['type'], 'warning')
        self.assertIn('1 no longer listed', answer['params']['message'])
        self.assertFalse(row.listed)
        self.assertEqual(row.user_ids, self.user)
        self.assertEqual(self.agent._apidaze_caller_ids(self.config), [CALLER])
        self.carrier()
        with self.assertRaises(AccessError):
            self.place_as(ASSIGNED)
        self.listed(ASSIGNED)
        self.assertTrue(row.listed)
        self.assertIn(ASSIGNED, self.agent._apidaze_caller_ids(self.config))

    def test_the_same_number_on_two_applications_is_two_rows(self):
        second = self.second_application()
        self.listed(ASSIGNED)
        self.listed(ASSIGNED, config=second)
        self.assertEqual(self.rows() | self.rows(second), self.Number.sudo().search([('e164', '=', ASSIGNED)]))
        self.assertEqual(self.Number.sudo().search_count([('e164', '=', ASSIGNED)]), 2)

    # Keeping buy and release out
    def test_the_client_gained_no_verb_and_a_sync_only_reads(self):
        """The public client is the call set plus number reads. It still has no way to buy a number."""
        verbs = {name for name, _member in inspect.getmembers(Client, inspect.isfunction)
                 if not name.startswith('_')}
        self.assertEqual(verbs, {'originate', 'call', 'children', 'hangup', 'validates', 'numbers',
                                 'external_scripts', 'update_external_script',
                                 'start_recording', 'stop_recording', 'recordings', 'recording_audio'})
        with patch.object(Client, '_request', return_value=[]) as request:
            Client('synthetic-app', 'synthetic-secret').numbers()
        request.assert_called_once_with('GET', 'numbers')
        source = inspect.getsource(Client)
        for word in ('buy', 'purchase', 'release', 'provision', 'order'):
            self.assertNotIn(word, source.lower())

    def test_no_method_buys_or_releases_a_number(self):
        for model in (self.Number, self.config):
            names = [name for name, _member in inspect.getmembers(type(model), inspect.isfunction)]
            self.assertFalse([name for name in names if any(
                word in name for word in ('buy', 'purchase', 'release', 'provision'))])

    # By hand
    def test_a_person_cannot_add_or_retarget_a_number(self):
        row = self.assigned()
        with self.assertRaises(ValidationError):
            self.Number.create({'config_id': self.config.id, 'e164': OTHER})
        with self.assertRaises(ValidationError):
            row.copy()
        for values in ({'e164': OTHER}, {'config_id': self.second_application().id}, {'listed': False}):
            with self.subTest(values), self.assertRaises(ValidationError):
                row.write(values)
        row.label = 'Fine'

    def test_rows_are_for_administrators_and_none_can_delete(self):
        row = self.assigned()
        with self.assertRaises(AccessError):
            self.Number.with_user(self.user).search([])
        admin = new_test_user(self.env, login='numbers_admin', groups='base.group_system')
        self.assertEqual(self.Number.with_user(admin).search([('id', '=', row.id)]), row)
        with self.assertRaises(AccessError):
            row.with_user(admin).unlink()

    def test_only_an_administrator_syncs(self):
        carrier = self.carrier()
        with self.assertRaises(AccessError):
            self.config.with_user(self.user).action_sync_numbers()
        self.assertFalse(carrier.requests)

    def test_a_sync_on_another_companys_application_is_refused(self):
        admin = new_test_user(self.env, login='numbers_admin', groups='base.group_system')
        _company, config = self.other_company()
        carrier = self.carrier()
        with self.assertRaises(AccessError):
            config.with_user(admin).action_sync_numbers()
        self.assertFalse(carrier.requests)

    def test_rules_hide_another_companys_numbers(self):
        admin = new_test_user(self.env, login='numbers_admin', groups='base.group_system')
        _company, config = self.other_company()
        self.listed(OTHER, config=config)
        self.assertTrue(self.rows(config))
        self.assertFalse(self.Number.with_user(admin).search([('config_id', '=', config.id)]))

    def test_a_number_goes_only_to_people_in_its_company(self):
        _company, config = self.other_company()
        row = self.listed(OTHER, config=config)
        with self.assertRaises(ValidationError):
            row.write({'user_ids': [(4, self.user.id)]})

    def test_an_application_with_numbers_stays_in_its_company(self):
        self.assigned()
        company = self.env['res.company'].create({'name': 'Elsewhere'})
        tool = self.env['connect.tool'].create({'name': 'Elsewhere', 'adapter': 'apidaze', 'company_id': company.id})
        # The tool moves with it, so that only the numbers stand in the way.
        with self.assertRaisesRegex(ValidationError, 'with numbers'):
            self.config.write({'company_id': company.id, 'tool_id': tool.id})

    def test_a_row_must_hold_a_whole_number_and_be_unique(self):
        Sync = type(self.Number)
        with patch.object(Sync, '_synced', return_value=True):
            with self.assertRaises(ValidationError):
                self.Number.create({'config_id': self.config.id, 'e164': '13125550111'})
            self.Number.create({'config_id': self.config.id, 'e164': ASSIGNED})
            with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError), self.env.cr.savepoint():
                self.Number.create({'config_id': self.config.id, 'e164': ASSIGNED})
                self.env.flush_all()

    # caller_ids per line
    def test_caller_ids_start_with_the_approved_one(self):
        self.assertEqual(self.agent._apidaze_caller_ids(self.config), [CALLER])
        self.listed(ASSIGNED, OTHER)
        self.assertEqual(self.agent._apidaze_caller_ids(self.config), [CALLER])
        self.rows().filtered(lambda row: row.e164 == OTHER).user_ids = self.user
        self.assertEqual(self.agent._apidaze_caller_ids(self.config), [CALLER, OTHER])
        self.rows().filtered(lambda row: row.e164 == ASSIGNED).user_ids = self.user
        self.assertEqual(self.agent._apidaze_caller_ids(self.config), [CALLER, ASSIGNED, OTHER])

    def test_an_assigned_number_that_is_the_approved_one_is_listed_once(self):
        self.assigned(CALLER)
        self.assertEqual(self.agent._apidaze_caller_ids(self.config), [CALLER])

    def test_caller_ids_need_one_approved_phone(self):
        self.assigned()
        self.endpoint.approved = False
        self.assertEqual(self.agent._apidaze_caller_ids(self.config), [])
        self.endpoint.approved = True
        make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': self.user.id, 'endpoint_type': 'sipaccount',
            'identity': 'second5078@sip.connect.invalid', 'caller_id': CALLER, 'approved': True})
        self.assertEqual(self.agent._apidaze_caller_ids(self.config), [])

    def test_caller_ids_are_per_application(self):
        self.assigned()
        second = self.second_application()
        row = self.listed(OTHER, config=second)
        row.user_ids = self.user
        self.assertEqual(self.agent._apidaze_caller_ids(self.config), [CALLER, ASSIGNED])
        self.assertEqual(self.agent._apidaze_caller_ids(second), [])

    def test_a_colleagues_number_is_not_mine(self):
        colleague = new_test_user(self.env, login='numbers_colleague', groups='base.group_user,connect.group_user')
        self.assigned(user=colleague)
        self.assertEqual(self.agent._apidaze_caller_ids(self.config), [CALLER])

    # Calling from one
    def test_a_call_from_an_assigned_number_carries_it_both_ways(self):
        self.assigned()
        carrier = self.carrier()
        self.place_as(ASSIGNED)
        intent = self.intent()
        self.assertEqual(intent.caller, ASSIGNED)
        self.assertEqual(carrier.sent('POST')[0].body['call_from'], ASSIGNED[1:])
        dial = fromstring(self.dial(carrier.fetches()[0])).find('./work/dial')
        self.assertEqual(dial.get('caller-id-number'), ASSIGNED[1:])

    def test_the_panels_caller_id_argument_reaches_the_call(self):
        self.assigned()
        self.user.connect_user.sudo().originate_provider = 'apidaze'
        carrier = self.carrier()
        self.settings.originate_call(DESTINATION, idempotency_key=self.key, caller_id=ASSIGNED)
        self.assertEqual(carrier.sent('POST')[0].body['call_from'], ASSIGNED[1:])

    def test_asking_for_nothing_keeps_the_approved_one(self):
        self.assigned()
        for blank in (None, False, ''):
            carrier = self.carrier()
            key = (str(blank) or 'blank').ljust(43, 'k')
            self.place_as(blank, key=key)
            self.assertEqual(carrier.sent('POST')[0].body['call_from'], CALLER[1:])
            self.intents.sudo().search([('key', '=', key)]).write({'state': 'completed'})

    def test_naming_the_approved_one_is_allowed(self):
        carrier = self.carrier()
        self.place_as(CALLER)
        self.assertEqual(self.intent().caller, CALLER)
        self.assertEqual(carrier.sent('POST')[0].body['call_from'], CALLER[1:])

    def assertRefused(self, caller_id):
        carrier = self.carrier()
        with self.assertRaises(AccessError) as caught:
            self.place_as(caller_id)
        self.assertIn('not available to you on this line', caught.exception.args[0])
        self.assertFalse(carrier.requests)
        self.assertFalse(self.intent())

    def test_a_number_nobody_assigned_is_refused(self):
        self.listed(ASSIGNED)
        self.assertRefused(ASSIGNED)

    def test_a_number_not_on_the_application_is_refused(self):
        self.assertRefused('+13125550144')

    def test_a_colleagues_number_is_refused(self):
        colleague = new_test_user(self.env, login='numbers_colleague', groups='base.group_user,connect.group_user')
        self.assigned(user=colleague)
        self.assertRefused(ASSIGNED)

    def test_my_number_on_another_application_is_refused(self):
        row = self.listed(ASSIGNED, config=self.second_application())
        row.user_ids = self.user
        self.assertRefused(ASSIGNED)

    def test_another_companys_number_is_refused(self):
        # The same person, in both companies, holds this number there. It does not reach this line.
        _company, config = self.other_company(members=[self.user])
        row = self.listed(OTHER, config=config)
        row.user_ids = self.user
        self.assertEqual(row.company_id, config.company_id)
        self.assertIn(OTHER, row.mapped('e164'))
        self.assertRefused(OTHER)

    def test_a_badly_formed_or_strange_value_is_refused(self):
        self.assigned()
        for value in ('13125550111', ' ' + ASSIGNED, [ASSIGNED], {'a': ASSIGNED}, 13125550111, True):
            with self.subTest(value):
                self.assertRefused(value)

    def test_a_replay_cannot_change_the_caller_id(self):
        self.assigned()
        carrier = self.carrier()
        self.place_as(ASSIGNED)
        self.assertEqual(len(carrier.sent('POST')), 1)
        with self.assertRaises(ValidationError):
            self.place_as(CALLER)
        self.place_as(ASSIGNED)
        self.place_as(None)
        self.assertEqual(len(carrier.sent('POST')), 1)
        self.assertEqual(self.intent().caller, ASSIGNED)

    # Taking it away
    def test_taking_the_number_away_stops_a_call_not_yet_dialed(self):
        row = self.assigned()
        carrier = self.carrier()
        self.place_as(ASSIGNED)
        row.user_ids = False
        self.assertIsNone(fromstring(self.fetch(carrier.fetches()[0])).find('./work/dial'))

    def test_taking_the_number_away_before_the_post_places_nothing(self):
        row = self.assigned()
        carrier = self.carrier()
        real = type(self.intents)._submit

        def revoke_then_submit(model, prepare, record):
            row.user_ids = False
            return real(model, prepare, record)
        with patch.object(type(self.intents), '_submit', revoke_then_submit):
            self.place_as(ASSIGNED)
        self.assertFalse(carrier.sent('POST'))
        self.assertEqual(self.words()[-1][0], 'failed')

    def test_an_old_call_can_still_close_and_the_line_still_works(self):
        row = self.assigned()
        carrier = self.carrier()
        self.place_as(ASSIGNED)
        row.user_ids = False
        self.assertTrue(self.config._client(self.endpoint, self.user, allow_disabled=True))
        self.settings._apidaze_end_call(self.key)
        self.assertTrue(carrier.sent('DELETE') or self.intent().stop)
        self.intent().sudo().write({'state': 'completed'})
        self.place_as(None, key='n' * 43)
        self.assertEqual(carrier.sent('POST')[-1].body['call_from'], CALLER[1:])

    def test_a_caller_id_from_nowhere_is_still_denied_custody(self):
        carrier = self.carrier()
        self.place()
        self.env.flush_all()
        self.env.cr.execute('UPDATE connect_apidaze_intent SET caller=%s WHERE id=%s', ['+13125550155', self.intent().id])
        self.env.invalidate_all()
        with self.assertRaises(AccessError):
            self.config._client(self.endpoint, self.user, allow_disabled=True)
        self.listed('+13125550155')
        self.assertTrue(self.config._client(self.endpoint, self.user, allow_disabled=True))
        self.assertTrue(carrier.requests)

    # Own numbers
    def test_every_number_on_the_application_is_an_own_number(self):
        self.listed(ASSIGNED)
        self.carrier()
        with self.assertRaises(UserError) as caught:
            self.place_as(None, destination=ASSIGNED)
        self.assertEqual(caught.exception.args[0], OWN_NUMBER)
        self.assertIn(CALLER, self.config._own_numbers(self.endpoint))
        self.assertIn(ASSIGNED, self.config._own_numbers(self.endpoint))

    def test_a_number_on_another_application_can_be_called(self):
        self.listed(ASSIGNED, config=self.second_application())
        carrier = self.carrier()
        self.place_as(None, destination=ASSIGNED)
        self.assertEqual(len(carrier.sent('POST')), 1)
        self.assertEqual(self.intent().destination, ASSIGNED)

    # What is refused
    def test_an_answer_of_another_shape_is_refused(self):
        self.assertEqual(wire.NUMBER, 'number')
        with self.assertRaises(ProviderError) as caught:
            listed_numbers({'unexpected': True})
        self.assertEqual(caught.exception.code, 'unexpected_shape')
