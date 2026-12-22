"""An APIdaze line in the Connect phone panel, on the fake carrier. No call, no real carrier."""
import json
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged
from odoo.tools.misc import file_path

from ..tools.dial_policy import EMERGENCY
from ..tools.parameters import parameter_key
from .call_case import CallCase
from .fixtures import BEARER, CALLER, DESTINATION, ENDPOINT, SEAT, browser_seat, build_line, make_endpoint


@tagged('post_install', '-at_install')
class TestPanelLine(CallCase):
    def setUp(self):
        super().setUp()
        self.people = self.env['connect.user'].with_user(self.user)

    def lines(self):
        return self.people.get_phone_lines('tab')['lines']

    def assert_no_line(self):
        self.assertEqual(self.people.get_client_token('tab'), {'token': False})
        self.assertEqual(self.lines(), [])

    def second_plan(self):
        plan = build_line(self.env, new_test_user(self.env, login='panel_line_other'), api_key='synthetic-second')[0]
        plan._turn_on_dialing()
        endpoint = make_endpoint(self.env, {
            'config_id': plan.id, 'user_id': self.user.id, 'endpoint_type': 'sipaccount',
            'identity': 'second5077@sip.connect.invalid', 'caller_id': CALLER, 'approved': True})
        self.env['connect.user.tool'].create({
            'user_id': self.user.connect_user.id, 'tool_id': plan.tool_id.id, 'use': 'voice', 'sequence': 90})
        return plan, endpoint

    def test_the_line_is_a_bridge_line_and_says_nothing_it_should_not(self):
        self.config.name = 'Sales plan'
        token_data = self.people.get_client_token('tab')
        self.assertEqual(token_data, {
            'media': 'bridge', 'label': self.config.name, 'caller_ids': [CALLER]})
        result = self.people.get_phone_lines('tab')
        self.assertFalse(result['error'])
        line = result['lines'][0]
        self.assertEqual(len(result['lines']), 1)
        self.assertEqual(line['key'], 'apidaze:%d' % self.config.id)
        self.assertEqual(line['tool_id'], self.config.tool_id.id)
        self.assertEqual((line['provider'], line['media']), ('apidaze', 'bridge'))
        self.assertEqual(line['token_data'], token_data)
        self.assertEqual(line['caller_ids'], [CALLER])
        self.assertNotIn('provider', line['token_data'])
        self.assertNotIn('capabilities', line['token_data'])
        said = json.dumps(result)
        for secret in ('synthetic-secret', 'synthetic-app', BEARER, self.config.callback_hash, SEAT, ENDPOINT):
            self.assertNotIn(secret, said)

    def test_a_sip_phone_and_a_browser_seat_give_different_lines_under_one_key(self):
        """The same plan is one line, a bridge for a SIP phone and a browser connection for a browser seat."""
        self.assertEqual(self.lines()[0]['media'], 'bridge')
        self.endpoint.write({'approved': False})
        browser_seat(self.config, self.user, CALLER)
        (line,) = self.lines()
        self.assertEqual((line['key'], line['provider'], line['media']),
                         ('apidaze:%d' % self.config.id, 'apidaze', 'browser'))
        self.assertTrue(line['token_data']['token'])
        self.assertNotIn('synthetic-secret', json.dumps(line))

    def test_a_browser_line_answers_only_and_is_first_run_until_the_panel_says_it_is_ready(self):
        self.endpoint.write({'approved': False})
        browser_seat(self.config, self.user, CALLER)
        token_data = self.people.get_client_token('tab')
        self.assertTrue(token_data['answers_only'])
        self.assertTrue(token_data['first_run'])
        self.assertEqual(self.settings.apidaze_ready(True, True), {})
        token_data = self.people.get_client_token('tab')
        self.assertTrue(token_data['answers_only'])
        self.assertFalse(token_data['first_run'])
        self.assertEqual(self.lines()[0]['token_data'], token_data)

    def test_a_sip_phone_says_nothing_about_answering_only(self):
        token_data = self.people.get_client_token('tab')
        self.assertNotIn('answers_only', token_data)
        self.assertNotIn('first_run', token_data)

    def test_a_sip_phone_sends_no_ring_number_so_the_panel_uses_its_own_words(self):
        self.assertNotIn('rings_first', self.people.get_client_token('tab'))
        self.assertNotIn('rings_first', self.lines()[0]['token_data'])

    def test_every_gate_takes_the_line_away(self):
        self.config.write({'dial_enabled': False})
        self.assertEqual(self.people.get_client_token('tab')['media'], 'bridge')
        self.assertTrue(self.lines())
        self.config._turn_on_dialing()
        row = self.user.connect_user.tool_assignment_ids
        credentials = self.env['ir.config_parameter'].sudo()
        secret = parameter_key(self.config.customer_identity, 'secret')
        extra = {'config_id': self.config.id, 'user_id': self.user.id, 'endpoint_type': 'sipaccount',
                 'identity': 'second5077@sip.connect.invalid', 'caller_id': CALLER, 'approved': True}
        gates = {
            'disabled': lambda: self.config.write({'enabled': False}),
            'connection unread': lambda: self.config.write({'script_readback_hash': 'c' * 64}),
            'no credential': lambda: credentials.set_param(secret, False),
            'no phone': lambda: self.endpoint.write({'approved': False}),
            'two phones': lambda: make_endpoint(self.env, extra),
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

    def test_a_plan_nobody_finished_adds_no_line(self):
        """Calling turned off still shows the line that exists. A plan with no assignment adds nothing."""
        self.config.write({'dial_enabled': False})
        lines = self.lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]['key'], 'apidaze:%d' % self.config.id)
        fresh = self.env['connect.apidaze.config'].create({
            'name': 'Unfinished', 'tool_id': self.env['connect.tool'].create({
                'name': 'Unfinished', 'adapter': 'apidaze', 'company_id': self.env.company.id}).id,
            'company_id': self.env.company.id})
        self.assertFalse(fresh.dial_enabled)
        self.assertEqual([line['key'] for line in self.lines()], ['apidaze:%d' % self.config.id])

    def test_two_plans_are_two_lines_each_under_its_own_tool(self):
        plan, _endpoint = self.second_plan()
        lines = self.lines()
        self.assertEqual([line['key'] for line in lines],
                         ['apidaze:%d' % self.config.id, 'apidaze:%d' % plan.id])
        self.assertEqual([line['mint_tool_id'] for line in lines], [self.config.tool_id.id, plan.tool_id.id])
        self.assertEqual([line['label'] for line in lines], [self.config.name, plan.name])

    def test_a_named_line_is_only_ever_the_callers_own(self):
        other = new_test_user(self.env, login='panel_line_owner', groups='base.group_user,connect.group_user')
        foreign, _endpoint = build_line(self.env, other, api_key='synthetic-foreign')
        foreign._turn_on_dialing()
        named = self.people.with_context(connect_tool_id=foreign.tool_id.id)
        with self.assertRaises(AccessError):
            named.get_client_token('tab')
        with self.assertRaises(AccessError):
            named.get_phone_lines('tab')
        self.assertEqual(named.sudo().get_client_token('tab'), {'token': False})
        own = self.people.with_context(connect_tool_id=self.config.tool_id.id)
        self.assertEqual(own.get_client_token('tab')['media'], 'bridge')

    def test_a_line_in_another_company_shows_no_line(self):
        elsewhere = self.env['res.company'].create({'name': 'Elsewhere'})
        self.user.company_ids |= elsewhere
        self.assertTrue(self.lines())
        self.user.company_id = elsewhere
        self.assert_no_line()

    def test_another_provider_is_left_alone(self):
        with patch.object(type(self.env['connect.user']), '_get_phone_provider', return_value='none_of_these'):
            self.assertEqual(self.people.get_client_token('tab'), {'token': False})

    def test_no_connect_user_is_no_line(self):
        nobody = new_test_user(self.env, login='panel_line_nobody', groups='base.group_user,connect.group_user')
        with patch.object(type(self.env['connect.user']), '_get_phone_provider', return_value='apidaze'):
            self.assertEqual(self.env['connect.user'].with_user(nobody).get_client_token('tab'), {'token': False})

    def test_a_twilio_person_with_a_row_that_cannot_call_yet_keeps_their_one_line(self):
        if 'twilio' not in self.env['connect.user']._fields['originate_provider'].get_values(self.env):
            self.skipTest('Needs connect_twilio')
        desk = self.env['connect.tool'].create({'name': 'Desk', 'adapter': 'twilio', 'company_id': False})
        self.env['connect.user.tool'].create({
            'user_id': self.user.connect_user.id, 'tool_id': desk.id, 'use': 'voice', 'sequence': 1})
        ConnectUser = type(self.env['connect.user'])
        mint = ConnectUser.get_client_token

        def get_client_token(model, nonce=False):
            if model._get_phone_provider() == 'twilio':
                return {'token': 'loopback'}
            return mint(model, nonce)
        with patch.object(ConnectUser, 'get_client_token', get_client_token):
            lines = self.lines()
        self.assertCountEqual(
            [(line['provider'], line['token_data']) for line in lines],
            [('twilio', {'token': 'loopback'}),
             ('apidaze', {'media': 'bridge', 'label': self.config.name, 'caller_ids': [CALLER]})])

    def test_no_in_call_control_is_offered_and_recording_follows_the_company_flag(self):
        channels = self.env['connect.channel']
        capabilities = self.lines()[0]['capabilities']
        self.assertTrue(capabilities)
        self.assertFalse(any(value for name, value in capabilities.items() if not name.startswith('recording_')))
        self.assertFalse(channels.softphone_capabilities('apidaze')['forward'])
        self.assertFalse(channels.softphone_capabilities('apidaze')['hold'])
        self.assertFalse(channels.softphone_capabilities('apidaze')['recording_pause'])
        with patch.object(type(channels), '_softphone_forward_other', create=True):
            self.assertTrue(channels.softphone_capabilities('other')['forward'])
        for action in ('forward', 'hold', 'resume', 'attended_start', 'attended_cancel', 'attended_complete',
                       'add_participant'):
            self.assertFalse(hasattr(channels, '_softphone_%s_apidaze' % action), action)

    def test_rpc_to_this_provider_is_gone(self):
        settings = self.env['connect.settings']
        for name in ('apidaze_originate', 'apidaze_cancel', 'apidaze_reconcile', 'apidaze_qualify'):
            self.assertFalse(hasattr(settings, name), name)

    def test_the_place_call_screen_is_gone(self):
        self.assertFalse(self.env.ref('connect_apidaze.menu_owned_call', raise_if_not_found=False))
        self.assertFalse(self.env.ref('connect_apidaze.action_owned_call', raise_if_not_found=False))
        paths = [path for path, *_rest in self.env['ir.asset']._get_asset_paths('web.assets_backend', {})]
        self.assertFalse([path for path in paths if path.startswith('/connect_apidaze/static/src/action')])
        self.assertIn('/connect_apidaze/static/src/transports/apidaze_transport.js', paths)
        with self.assertRaises(FileNotFoundError):
            file_path('connect_apidaze/static/src/action.js')

    def test_a_click_that_skips_the_panel_places_nothing(self):
        carrier = self.carrier()
        with self.assertRaisesRegex(UserError, 'phone panel'):
            self.settings.originate_call(DESTINATION)
        self.assertFalse(carrier.sent('POST'))
        self.assertFalse(self.intents.search([('user_id', '=', self.user.id)]))
        with self.assertRaisesRegex(UserError, EMERGENCY):
            self.settings.originate_call('911')

    def test_the_panels_press_places_one_call_and_hangs_it_up(self):
        carrier = self.dialing()
        self.assertEqual(self.intent().tool_id, self.config.tool_id)
        self.assertEqual(len(carrier.sent('POST')), 1)
        hangup = self.env['connect.channel'].with_user(self.user).hangup_softphone_call(
            {'provider': 'apidaze', 'call_ref': self.key, 'line_key': self.config._line_key()})
        self.assertEqual(hangup['state'], 'completed')
        self.assertEqual(len(carrier.sent('DELETE')), 1)
        self.assertEqual(self.words()[-1], ('ended', 'normal'))
        self.assertEqual({message['line_key'] for message in self.told}, {self.config._line_key()})

    def test_a_hang_up_is_only_for_the_callers_own_call(self):
        carrier = self.dialing()
        other = new_test_user(self.env, login='panel_line_stranger', groups='base.group_user,connect.group_user')
        self.env['connect.user'].create({'user': other.id})
        channels = self.env['connect.channel']
        payload = {'provider': 'apidaze', 'call_ref': self.key}
        with self.assertRaisesRegex(AccessError, 'not one of yours'):
            channels.with_user(other).hangup_softphone_call(payload)
        with self.assertRaises(AccessError):
            channels.with_user(self.env.ref('base.public_user')).hangup_softphone_call(payload)
        for wrong in (None, '', 7, 'x' * 43, ['k' * 43]):
            with self.subTest(wrong), self.assertRaisesRegex(AccessError, 'not one of yours'):
                channels.with_user(self.user).hangup_softphone_call({'provider': 'apidaze', 'call_ref': wrong})
        self.assertFalse(carrier.sent('DELETE'))
        self.assertEqual(self.intent().state, 'dialing')

    def test_a_hang_up_still_works_from_another_company(self):
        carrier = self.dialing()
        elsewhere = self.env['res.company'].create({'name': 'Elsewhere too'})
        self.user.company_ids |= elsewhere
        channels = self.env['connect.channel'].with_user(self.user).with_company(elsewhere)
        self.assertEqual(channels.hangup_softphone_call({'provider': 'apidaze', 'call_ref': self.key})['state'], 'completed')
        self.assertEqual(len(carrier.sent('DELETE')), 1)

    def test_one_line_person_with_a_line_that_cannot_call_keeps_only_what_works(self):
        tool = self.env['connect.tool'].create({'name': 'Other line', 'adapter': 'apidaze', 'company_id': self.env.company.id})
        self.env['connect.user.tool'].create({
            'user_id': self.user.connect_user.id, 'tool_id': tool.id, 'use': 'voice', 'sequence': 90})
        lines = self.lines()
        self.assertEqual([line['key'] for line in lines], ['apidaze:%d' % self.config.id])
