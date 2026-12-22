"""Who a line may ring, how many calls it may place, and the limits a dial carries.

Every carrier answer here comes from the fake. None of this shows that the carrier enforces any limit.
"""
from datetime import timedelta
from unittest.mock import patch
from xml.etree.ElementTree import fromstring

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

from ..tools import dial_policy
from ..tools.dial_policy import (
    ANYWHERE, CONFIG_CAP, EMERGENCY, HIGH_COST, NORTH_AMERICA, NOT_A_NUMBER, OUTSIDE_SCOPE,
    OWN_NUMBER, PREMIUM, SHORT, USER_CAP, cap_refusal, effective_talk, format_refusal,
    refusal)
from ..tools.client import Client
from ..tools.policy import digest, xml
from .fake_carrier import FakeCarrier
from .fixtures import BEARER, CALLER, DESTINATION, ENDPOINT, build_line, live_carrier, make_endpoint

CARIBBEAN = ('242', '246', '264', '268', '284', '345', '441', '473', '649', '658', '664',
             '721', '758', '767', '784', '809', '829', '849', '868', '869', '876')
OWN = (ENDPOINT, CALLER)
# number, North America answer, Any country answer
TABLE = [
    # Ordinary numbers, including ones that merely contain 911, 900 or 976.
    ('+13125550123', None, None),
    ('+12025550102', None, None),
    ('+14165550123', None, None),
    ('+18005550123', None, None),
    ('+13125550911', None, None),
    ('+13125559001', None, None),
    ('+13125559760', None, None),
    # Emergency and service numbers, however they are typed.
    ('911', EMERGENCY, EMERGENCY),
    ('+911', EMERGENCY, EMERGENCY),
    ('1911', EMERGENCY, EMERGENCY),
    ('+1911', EMERGENCY, EMERGENCY),
    ('9-1-1', EMERGENCY, EMERGENCY),
    (' 911 ', EMERGENCY, EMERGENCY),
    ('+19115550123', EMERGENCY, EMERGENCY),
    ('933', EMERGENCY, EMERGENCY),
    ('112', EMERGENCY, EMERGENCY),
    ('+112', EMERGENCY, EMERGENCY),
    ('999', EMERGENCY, EMERGENCY),
    ('000', EMERGENCY, EMERGENCY),
    ('+13129115555', EMERGENCY, EMERGENCY),
    # 900 and 976, as an area code and as an exchange.
    ('+19005550123', PREMIUM, PREMIUM),
    ('+19765550123', PREMIUM, PREMIUM),
    ('+13129760123', PREMIUM, PREMIUM),
    # Short numbers.
    ('5551', SHORT, SHORT),
    ('+19005', SHORT, SHORT),
    ('+1312555', SHORT, SHORT),
    ('+4412', SHORT, SHORT),
    # Not numbers, or not whole E.164.
    ('', NOT_A_NUMBER, NOT_A_NUMBER),
    ('call me', NOT_A_NUMBER, NOT_A_NUMBER),
    (None, NOT_A_NUMBER, NOT_A_NUMBER),
    (13125550123, NOT_A_NUMBER, NOT_A_NUMBER),
    ('13125550123', NOT_A_NUMBER, NOT_A_NUMBER),
    ('+1 312 555 0123', NOT_A_NUMBER, NOT_A_NUMBER),
    ('+1312555012', NOT_A_NUMBER, NOT_A_NUMBER),
    ('+131255501234', NOT_A_NUMBER, NOT_A_NUMBER),
    ('+11125550123', NOT_A_NUMBER, NOT_A_NUMBER),
    ('+13121550123', NOT_A_NUMBER, NOT_A_NUMBER),
    ('+01312555012', NOT_A_NUMBER, NOT_A_NUMBER),
    ('+1312555012345678', NOT_A_NUMBER, NOT_A_NUMBER),
    # Abroad depends on the scope.
    ('+442071838750', OUTSIDE_SCOPE, None),
    ('+33142685300', OUTSIDE_SCOPE, None),
    ('+911123456789', OUTSIDE_SCOPE, None),
]


class Base(TransactionCase):
    def setUp(self):
        super().setUp()
        self.user = new_test_user(self.env, login='dial_policy_agent',
                                  groups='base.group_user,connect.group_user')
        live_carrier(self)
        self.config, self.endpoint = build_line(self.env, self.user)
        self.settings = self.env['connect.settings'].with_user(self.user)
        self.intents = self.env['connect.apidaze.intent']
        self.parameters = self.env['ir.config_parameter'].sudo()
        self.parameters.set_param('connect.call_duration_limit', False)
        self.config._turn_on_dialing()
        self.calls = 0
        for active in (
                patch.object(type(self.intents), '_transaction', lambda model, fn: fn(model.env)),):
            active.start()
            self.addCleanup(active.stop)

    def originate(self, destination=DESTINATION, settings=None):
        self.calls += 1
        # An empty recordset is false, and connect.settings here always is one.
        settings = self.settings if settings is None else settings
        return settings._apidaze_place_call(destination, str(self.calls).ljust(43, 'k'))

    def close(self):
        self.intents.sudo().search([]).write({'state': 'completed'})

    def intent(self):
        return self.intents.sudo().search([('user_id', '=', self.user.id)], order='id desc', limit=1)

    def dial_of(self, script):
        return fromstring(script).find('./work/dial')

    def fetch(self, carrier):
        return self.intents._callback(self.config.id, BEARER, carrier.fetches()[0])

    def age(self, intents, hours):
        self.env.flush_all()
        self.env.cr.execute('UPDATE connect_apidaze_intent SET create_date = %s WHERE id = ANY(%s)',
                            [fields.Datetime.now() - timedelta(hours=hours), intents.ids])
        self.env.invalidate_all()

    def seed_calls(self, count, endpoint=None):
        """COUNT finished calls on ENDPOINT, without going through the carrier."""
        endpoint = endpoint or self.endpoint
        return self.intents.sudo().create([{
            'key': 'seed%d-%d' % (endpoint.id, index), 'endpoint_id': endpoint.id,
            'company_id': self.env.company.id, 'user_id': endpoint.user_id.id, 'config_id': endpoint.config_id.id,
            'endpoint': endpoint.identity, 'caller': endpoint.caller_id,
            'destination': DESTINATION, 'nonce_hash': digest('seed%d-%d' % (endpoint.id, index)),
            'expires': fields.Datetime.now(), 'state': 'completed',
        } for index in range(count)])

    def colleagues_phone(self, config, identity, caller):
        user = new_test_user(self.env, login='dial_policy_%s' % identity[1:],
                             groups='base.group_user,connect.group_user')
        return self.env['connect.apidaze.endpoint'].create({
            'config_id': config.id, 'user_id': user.id, 'endpoint_type': 'sipaccount',
            'identity': 'colleague%s@sip.connect.invalid' % identity[-4:], 'caller_id': caller})


@tagged('post_install', '-at_install')
class TestDialPolicy(Base):
    # The table
    def test_the_table_of_numbers(self):
        for destination, here, anywhere in TABLE:
            with self.subTest(destination=destination, scope=NORTH_AMERICA):
                self.assertEqual(refusal(destination, NORTH_AMERICA), here)
            with self.subTest(destination=destination, scope=ANYWHERE):
                self.assertEqual(refusal(destination, ANYWHERE), anywhere)

    def test_every_caribbean_area_code_is_refused_under_every_scope(self):
        self.assertEqual(dial_policy.HIGH_COST_NPA, frozenset(CARIBBEAN))
        for area in CARIBBEAN:
            for scope in (NORTH_AMERICA, ANYWHERE):
                with self.subTest(area=area, scope=scope):
                    self.assertEqual(refusal('+1%s5550123' % area, scope), HIGH_COST)

    def test_every_n11_is_refused_as_bare_digits_area_code_and_exchange(self):
        for first in '23456789':
            n11 = first + '11'
            for destination in (n11, '1' + n11, '+' + n11, '+1' + n11,
                                '+1%s5550123' % n11, '+1312%s0123' % n11):
                with self.subTest(destination=destination):
                    self.assertEqual(refusal(destination), EMERGENCY)
                    self.assertEqual(refusal(destination, ANYWHERE), EMERGENCY)

    def test_the_emergency_words_are_the_agreed_ones(self):
        self.assertEqual(EMERGENCY, 'Emergency and service numbers are not available on this line. Use your phone.')

    def test_own_numbers_are_refused_and_nobody_elses_are(self):
        for number in OWN:
            self.assertEqual(refusal(number, NORTH_AMERICA, OWN), OWN_NUMBER)
            self.assertEqual(refusal(number, ANYWHERE, OWN), OWN_NUMBER)
        self.assertIsNone(refusal(DESTINATION, NORTH_AMERICA, OWN))

    def test_an_emergency_number_is_told_so_even_if_it_is_listed_as_own(self):
        self.assertEqual(refusal('911', NORTH_AMERICA, {'911'}), EMERGENCY)

    def test_format_refusal_needs_no_line(self):
        self.assertEqual(format_refusal('911'), EMERGENCY)
        self.assertEqual(format_refusal('5551'), SHORT)
        self.assertIsNone(format_refusal('+442071838750'))
        self.assertIsNone(format_refusal(DESTINATION))

    # Refusals through the real entry points, in words, and with no carrier request
    def test_each_kind_of_refusal_says_why_and_nothing_reaches_the_carrier(self):
        for destination, words in (
                ('911', EMERGENCY), ('+13129115555', EMERGENCY), ('+19005550123', PREMIUM),
                ('+13129760123', PREMIUM), ('+18765550123', HIGH_COST), ('5551', SHORT),
                ('+442071838750', OUTSIDE_SCOPE), (CALLER, OWN_NUMBER),
                ('call me', NOT_A_NUMBER)):
            with self.subTest(destination=destination), FakeCarrier() as carrier:
                with self.assertRaises(UserError) as caught:
                    self.originate(destination)
                self.assertEqual(str(caught.exception), words)
                self.assertFalse(carrier.requests)
                self.assertFalse(self.intent())

    def test_a_click_to_call_is_refused_the_same_way(self):
        with FakeCarrier() as carrier, self.assertRaises(UserError) as caught:
            self.settings.originate_call('911', user=None, idempotency_key='c' * 43)
        self.assertEqual(str(caught.exception), EMERGENCY)
        self.assertFalse(carrier.requests)

    def test_an_emergency_number_is_told_so_with_no_line_and_with_a_call_open(self):
        with FakeCarrier():
            self.originate()
        with self.assertRaises(UserError) as open_call:
            self.originate('911')
        self.assertEqual(str(open_call.exception), EMERGENCY)
        self.close()
        self.user.connect_user.tool_assignment_ids.unlink()
        with self.assertRaises(UserError) as no_line:
            self.originate('911')
        self.assertEqual(str(no_line.exception), EMERGENCY)

    def test_any_number_in_scope_can_be_called(self):
        with FakeCarrier() as carrier:
            self.originate('+13125550123')
            script = self.fetch(carrier)
        self.assertEqual(self.dial_of(script).find('number').text, '13125550123')
        self.assertEqual(self.intent().destination, '+13125550123')
        self.assertEqual(self.intent().state, 'dialing')

    def test_any_country_lets_an_international_number_through_and_nothing_else(self):
        self.config.destination_scope = ANYWHERE
        for destination, words in (('+18765550123', HIGH_COST), ('+19005550123', PREMIUM), ('911', EMERGENCY)):
            with self.subTest(destination=destination), self.assertRaises(UserError) as caught:
                self.originate(destination)
            self.assertEqual(str(caught.exception), words)
        with FakeCarrier() as carrier:
            self.originate('+442071838750')
            self.assertEqual(self.dial_of(self.fetch(carrier)).find('number').text, '442071838750')

    def test_another_caller_id_on_the_application_is_an_own_number(self):
        other_user = new_test_user(self.env, login='dial_policy_colleague',
                                   groups='base.group_user,connect.group_user')
        self.env['connect.user'].create({'user': other_user.id})
        make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': other_user.id, 'endpoint_type': 'sipaccount',
            'identity': 'colleague5177@sip.connect.invalid', 'caller_id': '+13125550178', 'approved': True})
        with self.assertRaises(UserError) as caught:
            self.originate('+13125550178')
        self.assertEqual(str(caught.exception), OWN_NUMBER)

    # One approved endpoint
    def test_there_has_to_be_exactly_one_approved_endpoint(self):
        self.endpoint.approved = False
        with FakeCarrier() as carrier, self.assertRaisesRegex(AccessError, 'No SIP phone or browser seat is approved'):
            self.originate()
        self.assertFalse(carrier.requests)
        self.endpoint.approved = True
        make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': self.user.id, 'endpoint_type': 'sipaccount',
            'identity': 'second5177@sip.connect.invalid', 'caller_id': CALLER, 'approved': True})
        with FakeCarrier() as carrier, self.assertRaisesRegex(AccessError, 'More than one SIP phone'):
            self.originate()
        self.assertFalse(carrier.requests)

    def test_another_persons_endpoint_is_not_yours(self):
        other_user = new_test_user(self.env, login='dial_policy_other',
                                   groups='base.group_user,connect.group_user')
        self.endpoint.approved = False
        self.env['connect.user'].create({'user': other_user.id})
        make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': other_user.id, 'endpoint_type': 'sipaccount',
            'identity': 'colleague5177@sip.connect.invalid', 'caller_id': CALLER, 'approved': True})
        with self.assertRaisesRegex(AccessError, 'No SIP phone or browser seat is approved'):
            self.originate()

    def test_a_person_with_two_lines_uses_the_endpoint_on_the_named_line(self):
        config, endpoint = self.second_line()
        config._turn_on_dialing()
        parameters = self.parameters
        parameters.set_param('connect.apidaze.%s.api_key' % config.customer_identity, 'synthetic-second')
        parameters.set_param('connect.apidaze.%s.secret' % config.customer_identity, 'synthetic-secret')
        settings = self.settings.with_context(connect_tool_id=config.tool_id.id)
        with FakeCarrier() as carrier:
            self.originate(settings=settings)
        self.assertEqual(self.intent().endpoint_id, endpoint)
        self.assertEqual(carrier.sent('POST')[0].body['call_to'], endpoint.identity)

    def test_narrowing_the_scope_after_the_claim_stops_the_dial(self):
        self.config.destination_scope = ANYWHERE
        with FakeCarrier() as carrier:
            self.originate('+442071838750')
            self.config.destination_scope = NORTH_AMERICA
            self.assertEqual(self.fetch(carrier), xml())
        self.assertNotEqual(self.intent().state, 'dialing')

    def test_a_policy_refusal_stops_the_post_between_claim_and_prepare(self):
        steps = []

        def transaction(model, operation):
            steps.append(operation)
            if len(steps) == 2:  # Prepare: the administrator narrowed the scope just after the claim.
                self.config.destination_scope = NORTH_AMERICA
            return operation(model.env)

        self.config.destination_scope = ANYWHERE
        with patch.object(type(self.intents), '_transaction', transaction), FakeCarrier() as carrier:
            self.originate('+442071838750')
            self.assertFalse(carrier.sent('POST'))
        self.assertEqual(self.intent().state, 'unknown')

    # Caps: the boundary, from each side
    def test_cap_refusal_boundaries(self):
        self.assertIsNone(cap_refusal(59, 60, 999, 1000))
        self.assertEqual(cap_refusal(60, 60, 0, 1000), USER_CAP)
        self.assertEqual(cap_refusal(0, 60, 1000, 1000), CONFIG_CAP)
        self.assertEqual(cap_refusal(61, 60, 1001, 1000), USER_CAP)

    def test_the_call_under_the_person_cap_goes_and_the_one_at_it_does_not(self):
        self.config.calls_per_user_hour = 3
        self.seed_calls(2)
        with FakeCarrier() as carrier:
            self.originate()
        self.assertEqual(len(carrier.sent('POST')), 1)
        self.close()
        with FakeCarrier() as carrier, self.assertRaises(UserError) as caught:
            self.originate()
        self.assertEqual(str(caught.exception), USER_CAP)
        self.assertFalse(carrier.requests)

    def test_calls_over_an_hour_ago_do_not_count_for_the_person(self):
        self.config.calls_per_user_hour = 2
        calls = self.seed_calls(2)
        self.age(calls, 1.01)
        with FakeCarrier() as carrier:
            self.originate()
        self.assertEqual(len(carrier.sent('POST')), 1)
        self.close()
        self.age(calls, 0.99)
        with self.assertRaises(UserError) as caught:
            self.originate()
        self.assertEqual(str(caught.exception), USER_CAP)

    def test_another_persons_calls_do_not_count_for_you(self):
        self.config.calls_per_user_hour = 2
        self.seed_calls(5, self.colleagues_phone(self.config, '+13125550165', '+13125550166'))
        with FakeCarrier() as carrier:
            self.originate()
        self.assertEqual(len(carrier.sent('POST')), 1)

    def test_the_person_cap_counts_every_line_they_hold(self):
        self.config.calls_per_user_hour = 3
        _config, endpoint = self.second_line()
        self.seed_calls(1, endpoint)
        self.seed_calls(1)
        with FakeCarrier():
            self.originate()
        self.close()
        with self.assertRaises(UserError) as caught:
            self.originate()
        self.assertEqual(str(caught.exception), USER_CAP)

    def test_the_application_cap_counts_everyone_and_only_this_application(self):
        self.config.calls_per_config_day = 3
        other, _endpoint = self.second_line()
        self.seed_calls(5, self.colleagues_phone(other, '+13125550161', '+13125550162'))
        self.seed_calls(2, self.colleagues_phone(self.config, '+13125550163', '+13125550164'))
        with FakeCarrier():
            self.originate()
        self.close()
        with FakeCarrier() as carrier, self.assertRaises(UserError) as caught:
            self.originate()
        self.assertEqual(str(caught.exception), CONFIG_CAP)
        self.assertFalse(carrier.requests)

    def test_calls_over_a_day_ago_do_not_count_for_the_application(self):
        self.config.write({'calls_per_config_day': 2, 'calls_per_user_hour': 1000})
        calls = self.seed_calls(2)
        self.age(calls, 24.1)
        with FakeCarrier():
            self.originate()
        self.close()
        self.age(calls, 23.9)
        with self.assertRaises(UserError) as caught:
            self.originate()
        self.assertEqual(str(caught.exception), CONFIG_CAP)

    def test_a_replayed_key_is_not_a_new_call(self):
        self.config.calls_per_user_hour = 1
        with FakeCarrier() as carrier:
            first = self.settings._apidaze_place_call(DESTINATION, 'r' * 43)
            again = self.settings._apidaze_place_call(DESTINATION, 'r' * 43)
        self.assertEqual(first['intent_key'], again['intent_key'])
        self.assertEqual(len(carrier.sent('POST')), 1)

    def test_a_refused_number_does_not_use_up_the_cap(self):
        self.config.calls_per_user_hour = 1
        with self.assertRaises(UserError):
            self.originate('+19005550123')
        with FakeCarrier() as carrier:
            self.originate()
        self.assertEqual(len(carrier.sent('POST')), 1)

    def test_the_count_runs_inside_the_claim_under_both_locks(self):
        statements = []
        real_execute = type(self.env.cr).execute

        def execute(cr, query, params=None, *args, **kwargs):
            if 'pg_advisory_xact_lock' in str(query):
                statements.append(params[0])
            return real_execute(cr, query, params, *args, **kwargs)

        counted = []
        real_count = type(self.intents)._calls_since

        def calls_since(model, who, hours):
            counted.append(list(statements))
            return real_count(model, who, hours)

        with patch.object(type(self.env.cr), 'execute', execute), \
                patch.object(type(self.intents), '_calls_since', calls_since), FakeCarrier():
            self.originate()
        self.assertEqual(counted, [[16826, 16827], [16826, 16827]])

    # Limits: what the XML and the POST carry
    def test_the_defaults_are_the_proposal(self):
        fresh = self.env['connect.apidaze.config'].default_get(
            ['ring_limit', 'answer_window', 'talk_limit', 'destination_scope',
             'calls_per_user_hour', 'calls_per_config_day'])
        self.assertEqual(fresh, {'ring_limit': 30, 'answer_window': 60, 'talk_limit': 60,
                                 'destination_scope': NORTH_AMERICA, 'calls_per_user_hour': 60,
                                 'calls_per_config_day': 1000})

    def test_each_limit_has_help_that_says_where_it_starts(self):
        for name in ('ring_limit', 'answer_window', 'talk_limit', 'destination_scope',
                     'calls_per_user_hour', 'calls_per_config_day'):
            with self.subTest(name=name):
                self.assertIn('starts', self.config._fields[name].help.lower())
        self.assertIn('Starts low', self.config._fields['talk_limit'].help)
        self.assertIn('Retired', self.config._fields['duration_limit'].help)

    def test_limits_reach_the_script_and_the_post(self):
        self.config.write({'ring_limit': 40, 'answer_window': 80, 'talk_limit': 90})
        with FakeCarrier() as carrier:
            self.originate()
            dial = self.dial_of(self.fetch(carrier))
        self.assertEqual(carrier.sent('POST')[0].body['dial_timeout'], 40)
        self.assertEqual(dial.get('timeout'), '40')
        self.assertEqual(dial.get('max-call-duration'), '90')

    def test_the_old_sixty_and_thirty_are_gone(self):
        self.config.write({'ring_limit': 120, 'answer_window': 150, 'talk_limit': 3600})
        with FakeCarrier() as carrier:
            self.originate()
            dial = self.dial_of(self.fetch(carrier))
        self.assertEqual(carrier.sent('POST')[0].body['dial_timeout'], 120)
        self.assertEqual((dial.get('timeout'), dial.get('max-call-duration')), ('120', '3600'))

    def test_the_default_script_states_the_proposal(self):
        with FakeCarrier() as carrier:
            self.originate()
            dial = self.dial_of(self.fetch(carrier))
        self.assertEqual((dial.get('timeout'), dial.get('max-call-duration')), ('30', '60'))
        self.assertEqual(carrier.sent('POST')[0].body['dial_timeout'], 30)

    def test_max_call_duration_is_always_there(self):
        for script in (xml(DESTINATION), xml(DESTINATION, 1), xml(DESTINATION, 0), xml(DESTINATION, 7200, CALLER, ring=1)):
            with self.subTest(script=script):
                self.assertTrue(int(self.dial_of(script).get('max-call-duration')) >= 1)
                self.assertTrue(int(self.dial_of(script).get('timeout')) >= 1)

    def test_xml_applies_no_ceiling_of_its_own(self):
        dial = self.dial_of(xml(DESTINATION, 7200, ring=300))
        self.assertEqual((dial.get('timeout'), dial.get('max-call-duration')), ('300', '7200'))

    def test_core_limit_applies_when_smaller_and_set(self):
        for core, expected in (('30', 30), (30, 30), ('60', 60), ('7200', 60), (False, 60), (None, 60),
                               ('', 60), ('0', 60), ('-5', 60), ('soon', 60)):
            with self.subTest(core=core):
                self.assertEqual(effective_talk(60, core), expected)

    def test_core_limit_reaches_the_script(self):
        self.parameters.set_param('connect.call_duration_limit', '25')
        with FakeCarrier() as carrier:
            self.originate()
            self.assertEqual(self.intent().duration_limit, 25)
            self.assertEqual(self.dial_of(self.fetch(carrier)).get('max-call-duration'), '25')

    def test_a_larger_core_limit_does_not_raise_the_talk_limit(self):
        self.parameters.set_param('connect.call_duration_limit', '7200')
        with FakeCarrier() as carrier:
            self.originate()
            self.assertEqual(self.dial_of(self.fetch(carrier)).get('max-call-duration'), '60')

    def test_lowering_a_limit_after_the_claim_applies_and_raising_it_does_not(self):
        with FakeCarrier() as carrier:
            self.originate()
            self.config.write({'talk_limit': 20})
            self.assertEqual(self.dial_of(self.fetch(carrier)).get('max-call-duration'), '20')
        self.close()
        with FakeCarrier() as carrier:
            self.originate()
            self.config.write({'talk_limit': 500})
            self.assertEqual(self.dial_of(self.fetch(carrier)).get('max-call-duration'), '20')

    # The answer window
    def test_the_answer_window_sets_when_the_intent_expires(self):
        self.config.write({'answer_window': 100})
        before = fields.Datetime.now()
        with FakeCarrier():
            self.originate()
        seconds = (self.intent().expires - before).total_seconds()
        self.assertTrue(99 <= seconds <= 102, seconds)

    def test_the_talk_limit_does_not_set_when_the_intent_expires(self):
        self.config.write({'talk_limit': 3600})
        before = fields.Datetime.now()
        with FakeCarrier():
            self.originate()
        # The answer window (60 by default), plus a moment: never the talk limit.
        self.assertLessEqual((self.intent().expires - before).total_seconds(), 62)

    def test_an_answer_after_the_window_does_not_dial(self):
        with FakeCarrier() as carrier:
            self.originate()
            self.intent().expires = fields.Datetime.now() - timedelta(seconds=1)
            self.assertEqual(self.fetch(carrier), xml())
        self.assertNotEqual(self.intent().state, 'dialing')

    def test_an_answer_with_a_little_window_left_dials_for_the_full_talk_limit(self):
        with FakeCarrier() as carrier:
            self.originate()
            self.intent().expires = fields.Datetime.now() + timedelta(seconds=5)
            dial = self.dial_of(self.fetch(carrier))
        self.assertEqual(dial.get('max-call-duration'), '60')

    # Bad limits
    def test_limits_out_of_range_are_refused(self):
        for values in ({'ring_limit': 0}, {'ring_limit': -1}, {'ring_limit': 601, 'answer_window': 700},
                       {'answer_window': 29}, {'talk_limit': 0}, {'talk_limit': -60},
                       {'calls_per_user_hour': 0}, {'calls_per_config_day': 0}):
            with self.subTest(**values), self.assertRaises(ValidationError):
                self.config.write(values)
        self.config.write({'ring_limit': 600, 'answer_window': 630})
        self.config.write({'ring_limit': 1, 'answer_window': 31, 'talk_limit': 1,
                           'calls_per_user_hour': 1, 'calls_per_config_day': 1})

    def test_a_scope_nobody_listed_is_refused(self):
        with self.assertRaises(ValueError):
            self.config.destination_scope = 'mars'

    def test_the_old_limit_field_is_neither_checked_nor_read(self):
        self.config.duration_limit = 9999
        with FakeCarrier() as carrier:
            self.originate()
            self.assertEqual(self.dial_of(self.fetch(carrier)).get('max-call-duration'), '60')

    def test_the_ring_clamp_in_the_client_follows_what_it_is_given(self):
        client = Client('synthetic', 'synthetic')
        with FakeCarrier() as carrier:
            for given, sent in ((45, 45), (601, 600), (0, 1)):
                client.originate('agent@sip.invalid', CALLER, 'n' * 43, 'US-EAST', dial_timeout=given)
                self.assertEqual(carrier.sent('POST')[-1].body['dial_timeout'], sent)

    # The screens
    def test_the_form_shows_the_limits_and_not_the_old_field(self):
        arch = self.env.ref('connect_apidaze.view_connect_apidaze_config_form').arch
        for name in ('ring_limit', 'answer_window', 'talk_limit', 'destination_scope',
                     'calls_per_user_hour', 'calls_per_config_day'):
            self.assertIn('name="%s"' % name, arch)
        self.assertNotIn('name="duration_limit"', arch)
        self.assertNotIn('name="duration_limit"', self.env.ref('connect_apidaze.view_connect_apidaze_config_list').arch)

    def second_line(self):
        tool = self.env['connect.tool'].create({'name': 'Second', 'adapter': 'apidaze',
                                                'company_id': self.env.company.id})
        self.env['connect.user.tool'].create({'user_id': self.user.connect_user.id, 'tool_id': tool.id,
                                              'use': 'voice', 'sequence': 50})
        config = self.env['connect.apidaze.config'].create({
            'name': 'Second', 'tool_id': tool.id, 'company_id': self.env.company.id,
            'application_hash': digest('synthetic-second'), 'callback_hash': digest(BEARER),
            'script_readback_hash': digest(BEARER), 'enabled': True})
        endpoint = make_endpoint(self.env, {
            'config_id': config.id, 'user_id': self.user.id, 'endpoint_type': 'sipaccount',
            'identity': 'second5155@sip.connect.invalid', 'caller_id': '+13125550156', 'approved': True})
        return config, endpoint
