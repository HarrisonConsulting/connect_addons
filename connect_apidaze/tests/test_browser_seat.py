"""A browser seat as the panel sees it, on the fake carrier.

A person with an approved browser seat gets the key the browser connects with and the host it connects to,
and never the secret. One approved seat per person per plan rings first, whichever kind it is.
"""
import json
from uuid import uuid4

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import new_test_user, tagged

from ..tools import words
from ..tools.parameters import parameter_key
from ..tools.policy import browser_identity, wss_url
from .call_case import CallCase
from .fixtures import BEARER, CALLER, ENDPOINT, SEAT, browser_seat, make_endpoint, shell_endpoints

HOSTS = {'US-EAST': 'us1', 'US-WEST': 'us2', 'EU-CENTRAL': 'eu1', 'EU-WEST': 'eu2', 'AP-SOUTHEAST': 'ap1'}
SECRET = 'synthetic-secret'
API_KEY = 'synthetic-app'


@tagged('post_install', '-at_install')
class TestBrowserSeat(CallCase):
    def setUp(self):
        super().setUp()
        self.endpoint.write({'approved': False})
        self.seat = browser_seat(self.config, self.user, CALLER)
        self.people = self.env['connect.user'].with_user(self.user)

    def lines(self):
        return self.people.get_phone_lines('tab')['lines']

    def assert_no_line(self):
        self.assertEqual(self.people.get_client_token('tab'), {'token': False})
        self.assertEqual(self.lines(), [])

    def person(self, tag):
        user = new_test_user(self.env, login='browser_seat_%s_%s' % (tag, uuid4().hex[:8]),
                             groups='base.group_user,connect.group_user')
        self.env['connect.user'].create({'user': user.id})
        return user

    def test_browser_line_carries_key_and_host_never_secret(self):
        """The browser line holds the application key and the host, and nothing that could place a call."""
        self.config.name = 'Sales plan'
        token_data = self.people.get_client_token('tab')
        self.assertEqual(token_data, {
            'token': API_KEY, 'media': 'browser', 'wss': wss_url(self.config.region),
            'label': 'Sales plan', 'caller_ids': [CALLER], 'answers_only': True, 'first_run': True})
        result = self.people.get_phone_lines('tab')
        self.assertFalse(result['error'])
        (line,) = result['lines']
        self.assertEqual(line['key'], 'apidaze:%d' % self.config.id)
        self.assertEqual((line['provider'], line['media']), ('apidaze', 'browser'))
        self.assertEqual(line['token_data'], token_data)
        self.assertEqual(line['caller_ids'], [CALLER])
        said = json.dumps(result)
        for secret in (SECRET, BEARER, self.config.callback_hash, SEAT, ENDPOINT, self.config.application_hash):
            self.assertNotIn(secret, said)

    def test_an_approved_seat_rings_and_one_that_is_not_approved_does_not(self):
        """Only an approved browser seat is rung for a call to a number its person holds."""
        number = self.env['connect.apidaze.number']
        number._apply_listed(self.config, ['+12025550177'])
        row = number.search([('config_id', '=', self.config.id), ('e164', '=', '+12025550177')])
        row.write({'user_ids': [(6, 0, self.user.ids)]})
        self.assertEqual(row._inbound_target(), (self.user, self.seat))
        (stage,) = row._inbound_stages([0])
        self.assertEqual(stage.browsers, (self.seat.id,))
        self.seat.write({'approved': False})
        self.assertIsNone(row._inbound_target())
        (stage,) = row._inbound_stages([0])
        self.assertFalse(stage.browsers or stage.phones or stage.people)

    def test_a_person_without_an_approved_browser_seat_is_given_no_key(self):
        """Anyone holding the key can make the carrier fetch the script, so only an approved seat gets it."""
        self.seat.write({'approved': False})
        self.assert_no_line()

    def test_browser_line_needs_approved_seat_and_ready_plan(self):
        """Every gate takes the line away, and only a seat the person holds gives them the key."""
        self.config.write({'dial_enabled': False})
        self.assertEqual(self.people.get_client_token('tab')['media'], 'browser')
        self.assertTrue(self.lines())
        self.config._turn_on_dialing()
        row = self.user.connect_user.tool_assignment_ids
        credentials = self.env['ir.config_parameter'].sudo()
        secret = parameter_key(self.config.customer_identity, 'secret')
        gates = {
            'disabled': lambda: self.config.write({'enabled': False}),
            'connection unread': lambda: self.config.write({'script_readback_hash': 'c' * 64}),
            'no credential': lambda: credentials.set_param(secret, False),
            'seat not approved': lambda: self.seat.write({'approved': False}),
            'seat archived': lambda: self.seat.write({'active': False}),
            'backup row': lambda: row.write({'role': 'backup'}),
            'message row': lambda: row.write({'use': 'message'}),
            'row gone': lambda: row.unlink(),
            'tool retired': lambda: self.config.tool_id.write({'active': False}),
        }
        for name, close in gates.items():
            with self.subTest(name), self.env.cr.savepoint() as point:
                self.assertTrue(self.lines())
                close()
                self.env.invalidate_all()
                try:
                    self.assert_no_line()
                finally:
                    point.rollback()
                    self.env.invalidate_all()
        stranger = self.person('stranger')
        self.env['connect.user.tool'].create({
            'user_id': stranger.connect_user.id, 'tool_id': self.config.tool_id.id, 'use': 'voice'})
        people = self.env['connect.user'].with_user(stranger)
        self.assertEqual(people.get_client_token('tab'), {'token': False})
        self.assertNotIn(API_KEY, json.dumps(people.get_phone_lines('tab')))

    def test_browser_line_region_picks_host(self):
        """The plan's region names the host the browser connects to."""
        for region, host in HOSTS.items():
            with self.subTest(region):
                self.config.write({'region': region})
                token_data = self.people.get_client_token('tab')
                self.assertEqual(token_data['wss'], 'wss://webrtc.%s.apidaze.io:4062' % host)
                self.assertEqual(self.lines()[0]['token_data']['wss'], token_data['wss'])

    def test_only_the_shell_can_approve_a_browser_seat(self):
        """Allowed on a browser row, a create that approves one and a context value a request sends all refuse."""
        other = self.person('approval')
        values = {'config_id': self.config.id, 'user_id': other.id, 'endpoint_type': 'browser',
                  'identity': browser_identity(other.id), 'caller_id': CALLER}
        Endpoint = self.env['connect.apidaze.endpoint']
        with self.assertRaisesRegex(AccessError, 'shell only'):
            Endpoint.create(dict(values, approved=True))
        made = make_endpoint(self.env, values)
        self.assertFalse(made.approved)
        for name, attempt in (
                ('write', lambda: made.write({'approved': True})),
                ('sudo', lambda: made.sudo().write({'approved': True})),
                ('a context value', lambda: made.with_context(connect_apidaze_browser_approval=True).write({'approved': True})),
                ('a SIP seat turned into an approved browser seat',
                 lambda: self.endpoint.write({'endpoint_type': 'browser', 'approved': True}))):
            with self.subTest(name), self.assertRaisesRegex(AccessError, 'shell only'):
                attempt()
        self.assertFalse(made.approved)
        self.assertEqual(self.env['connect.user'].with_user(other).get_client_token('tab'), {'token': False})
        shell_endpoints(self.env).browse(made.id).write({'approved': True})
        self.assertTrue(made.approved)

    def test_browser_seat_identity_is_its_person(self):
        """The identity is derived on the server, so a seat can never name someone else's."""
        self.assertEqual(self.seat.identity, browser_identity(self.user.id))
        self.assertEqual(self.seat.display_name, 'In the browser')
        other = self.person('other')
        made = make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': other.id, 'endpoint_type': 'browser',
            'identity': browser_identity(self.user.id), 'caller_id': CALLER})
        self.assertEqual(made.identity, browser_identity(other.id))
        shell_endpoints(self.env).browse(made.id).write({'approved': True})
        self.assertTrue(made.approved)
        made.write({'user_id': self.user.id})
        self.assertEqual(made.identity, browser_identity(self.user.id))
        self.assertFalse(made.approved, 'A seat moved to another person is a different seat, so approval goes.')
        self.seat.write({'user_id': other.id})
        self.assertEqual(self.seat.identity, browser_identity(other.id))
        self.assertFalse(self.seat.approved)
        self.assert_no_line()

    def test_one_ring_first_seat_per_person_per_plan(self):
        """A person holds one approved, active seat on a plan, whichever kind it is."""
        sip = {'config_id': self.config.id, 'user_id': self.user.id, 'endpoint_type': 'sipaccount',
               'identity': 'second5081@sip.connect.invalid', 'caller_id': CALLER}
        with self.assertRaisesRegex(ValidationError, words.ONE_SEAT), self.cr.savepoint():
            make_endpoint(self.env, dict(sip, approved=True))
        resting = make_endpoint(self.env, dict(sip, approved=False))
        with self.assertRaisesRegex(ValidationError, words.ONE_SEAT), self.cr.savepoint():
            resting.write({'approved': True})
        with self.assertRaisesRegex(ValidationError, words.ONE_SEAT), self.cr.savepoint():
            browser_seat(self.config, self.user, CALLER)
        self.seat.write({'approved': False})
        resting.write({'approved': True})
        with self.assertRaisesRegex(ValidationError, words.ONE_SEAT), self.cr.savepoint():
            self.seat.write({'approved': True})
        resting.write({'approved': False})
        self.seat.write({'approved': True})
        self.assertEqual(self.user.connect_user._apidaze_seat(self.config), self.seat)
        other = self.person('other')
        elsewhere = browser_seat(self.config, other, CALLER)
        self.assertTrue(elsewhere.approved)

    def test_sip_seat_still_gives_bridge_line(self):
        """A person whose seat is a SIP phone keeps the bridge line, with no key and no host."""
        self.seat.write({'approved': False})
        self.endpoint.write({'approved': True})
        token_data = self.people.get_client_token('tab')
        self.assertEqual(token_data, {'media': 'bridge', 'label': self.config.name, 'caller_ids': [CALLER]})
        (line,) = self.lines()
        self.assertEqual((line['provider'], line['media']), ('apidaze', 'bridge'))
        said = json.dumps(self.lines()).replace(self.config.name, '')
        for private in (API_KEY, SECRET, 'webrtc'):
            self.assertNotIn(private, said)

    def test_turn_on_accepts_browser_seat(self):
        """Calling can be turned on when the only approved seat is a browser seat."""
        self.config.write({'dial_enabled': False})
        self.assertEqual(self.config._turn_on_problem_codes(), [])
        self.config._turn_on_dialing()
        self.assertTrue(self.config.dial_enabled)
        self.config.write({'dial_enabled': False})
        for name, close in (('not approved', lambda: self.seat.write({'approved': False})),
                            ('archived', lambda: self.seat.write({'active': False}))):
            with self.subTest(name), self.env.cr.savepoint() as point:
                close()
                self.assertEqual(self.config._turn_on_problem_codes(), ['phone'])
                with self.assertRaisesRegex(ValidationError, words.TURN_ON_WORDS['phone']):
                    self.config._turn_on_dialing()
                point.rollback()
                self.env.invalidate_all()
