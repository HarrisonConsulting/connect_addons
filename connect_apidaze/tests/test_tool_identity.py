"""Which line a call is on comes from the person's rows and never moves their stored selections.

Every carrier answer here is a mock, so nothing is claimed about the carrier.
"""
import secrets
from unittest.mock import Mock, patch
from uuid import uuid4

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

from ..tools.policy import digest, xml
from .fixtures import SEAT, call_record, live_carrier, make_endpoint, post_ack

CALLER = '+12025550101'
DESTINATION = '+12025550102'


class ReachedTwilio(Exception):
    pass


@tagged('post_install', '-at_install')
class TestToolIdentity(TransactionCase):
    def setUp(self):
        super().setUp()
        live_carrier(self)
        self.user = new_test_user(self.env, login='apidaze_tool_agent',
                                  groups='base.group_user,connect.group_user')
        self.agent = self.env['connect.user'].create({'user': self.user.id})
        self.bearer = 'b' * 43
        self.tool, self.config, self.endpoint = self.line('First plan')
        self.settings = self.env['connect.settings'].with_user(self.user)
        self.intents = self.env['connect.apidaze.intent']
        self.client = Mock()
        self.client.originate.return_value = post_ack()
        self.client.children.return_value = []
        patches = [
            patch.object(type(self.config), '_client', return_value=self.client),
            patch.object(type(self.config), '_placing_client', return_value=self.client),
            patch.object(type(self.intents), '_transaction', lambda model, fn: fn(model.env)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def line(self, name, owner=None):
        """An application with an approved SIP phone for the owner. No row yet."""
        tool = self.env['connect.tool'].create({
            'name': name, 'adapter': 'apidaze', 'company_id': self.env.company.id})
        config = self.env['connect.apidaze.config'].create({
            'name': name, 'tool_id': tool.id, 'company_id': self.env.company.id,
            'callback_hash': digest(self.bearer), 'application_hash': digest(name),
            'script_readback_hash': digest(self.bearer), 'enabled': True})
        endpoint = make_endpoint(self.env, {
            'config_id': config.id, 'user_id': (owner or self.user).id,
            'identity': SEAT, 'endpoint_type': 'sipaccount', 'caller_id': CALLER, 'approved': True})
        # Calling is turned on only once a SIP phone exists on the plan.
        config._turn_on_dialing()
        return tool, config, endpoint

    def row(self, tool, agent=None, **values):
        return self.env['connect.user.tool'].create(dict({
            'user_id': (agent or self.agent).id, 'tool_id': tool.id, 'use': 'voice',
            'sequence': 20}, **values))

    def twilio_first(self):
        """Twilio's row first, the APIdaze row second. Returns the stored selections to hold."""
        if 'twilio' not in self.env['connect.user']._fields['originate_provider'].get_values(self.env):
            self.skipTest('The Twilio module is not installed in this database.')
        twilio = self.env['connect.tool'].create({
            'name': 'Twilio test', 'adapter': 'twilio', 'company_id': self.env.company.id})
        self.row(twilio, sequence=10, use='both')
        self.row(self.tool)
        stored = self.stored()
        self.assertEqual(stored['originate_provider'], 'twilio')
        self.assertEqual(stored['message_provider'], 'twilio')
        return twilio, stored

    def stored(self):
        self.agent.invalidate_recordset()
        return {'originate_provider': self.agent.originate_provider,
                'message_provider': self.agent.message_provider}

    def intent(self):
        return self.intents.search([('user_id', '=', self.user.id)])

    def assert_refused_before_any_request(self, method=None, error=AccessError):
        before = len(self.intent())
        with self.assertRaises(error):
            (method or (lambda: self.settings._apidaze_place_call(DESTINATION, secrets.token_urlsafe(32))))()
        self.client.originate.assert_not_called()
        self.assertEqual(len(self.intent()), before)

    def test_twilio_first_routes_to_twilio_with_no_context(self):
        twilio, stored = self.twilio_first()
        self.assertEqual(self.settings._get_originate_provider(), 'twilio')
        with patch.object(type(self.env['connect.settings']), 'get_client', side_effect=ReachedTwilio()):
            with self.assertRaises(ReachedTwilio):
                self.settings.originate_call(DESTINATION)
            with self.assertRaises(ReachedTwilio):
                self.settings.with_context(connect_tool_id=twilio.id).originate_call(DESTINATION)
        self.assertFalse(self.intent())
        self.client.originate.assert_not_called()
        self.assertEqual(self.stored(), stored)

    def test_twilio_first_routes_to_apidaze_with_context(self):
        _twilio, stored = self.twilio_first()
        scoped = self.settings.with_context(connect_tool_id=self.tool.id)
        self.assertEqual(scoped._get_originate_provider(), 'apidaze')
        with patch.object(type(self.env['connect.settings']), 'get_client', side_effect=ReachedTwilio()):
            result = scoped.originate_call(DESTINATION, idempotency_key=secrets.token_urlsafe(32))
        self.assertEqual(result['state'], 'unknown')
        self.client.originate.assert_called_once()
        self.assertEqual(self.intent().tool_id, self.tool)
        self.assertEqual(self.stored(), stored)

    def test_apidaze_first_routes_to_apidaze_with_no_context(self):
        self.row(self.tool)
        stored = self.stored()
        self.assertEqual(stored['originate_provider'], 'apidaze')
        self.settings.originate_call(DESTINATION, idempotency_key=secrets.token_urlsafe(32))
        self.client.originate.assert_called_once()
        self.assertEqual(self.intent().tool_id, self.tool)
        self.assertEqual(self.stored(), stored)

    def test_the_named_tool_picks_the_application_and_no_name_picks_the_first_row(self):
        second_tool, second_config, second_endpoint = self.line('Second plan')
        self.row(self.tool, sequence=10)
        self.row(second_tool, sequence=20)
        stored = self.stored()
        self.settings.with_context(connect_tool_id=second_tool.id).originate_call(DESTINATION, idempotency_key=secrets.token_urlsafe(32))
        chosen = self.intent()
        self.assertEqual(chosen.tool_id, second_tool)
        self.assertEqual(chosen.config_id, second_config)
        self.assertEqual(chosen.endpoint_id, second_endpoint)
        chosen.write({'state': 'completed'})
        self.settings.originate_call(DESTINATION, idempotency_key=secrets.token_urlsafe(32))
        self.assertEqual((self.intent() - chosen).config_id, self.config)
        self.assertEqual(self.stored(), stored)

    def test_a_row_is_the_authority_and_the_stored_selection_grants_nothing(self):
        self.agent.originate_provider = 'apidaze'
        self.assert_refused_before_any_request()
        with self.assertRaises(AccessError):
            self.config.with_user(self.user).sudo()._authorize_custody(self.endpoint, self.user)
        self.assertEqual(self.settings._get_originate_provider(), 'apidaze')
        self.assert_refused_before_any_request(lambda: self.settings.originate_call(DESTINATION, idempotency_key=secrets.token_urlsafe(32)))

    def test_only_a_live_voice_row_of_this_tool_is_a_line(self):
        self.row(self.tool)
        row = self.agent.tool_assignment_ids
        scoped = self.settings.with_context(connect_tool_id=self.tool.id)
        custody = self.config.with_user(self.user).sudo()
        for name, revoke, restore in (
                ('backup row', {'role': 'backup'}, {'role': 'active'}),
                ('message only', {'use': 'message'}, {'use': 'voice'})):
            with self.subTest(name):
                row.write(revoke)
                self.assert_refused_before_any_request(lambda: scoped._apidaze_place_call(DESTINATION, secrets.token_urlsafe(32)))
                with self.assertRaises(AccessError):
                    custody._authorize_custody(self.endpoint, self.user)
                row.write(restore)
        self.tool.active = False
        self.assert_refused_before_any_request(lambda: scoped._apidaze_place_call(DESTINATION, secrets.token_urlsafe(32)))
        with self.assertRaises(AccessError):
            custody._authorize_custody(self.endpoint, self.user)
        self.tool.active = True
        custody._authorize_custody(self.endpoint, self.user)

    def test_another_persons_tool_and_a_tool_on_another_provider_are_refused(self):
        self.row(self.tool)
        foreign_tool, _config, _endpoint = self.line('Not mine')
        scoped = self.settings.with_context(connect_tool_id=foreign_tool.id)
        self.assert_refused_before_any_request(lambda: scoped.originate_call(DESTINATION, idempotency_key=secrets.token_urlsafe(32)))
        self.assert_refused_before_any_request(lambda: scoped._apidaze_place_call(DESTINATION, secrets.token_urlsafe(32)))
        if 'twilio' in self.env['connect.user']._fields['originate_provider'].get_values(self.env):
            twilio = self.env['connect.tool'].create({
                'name': 'Twilio elsewhere', 'adapter': 'twilio', 'company_id': self.env.company.id})
            with self.assertRaisesRegex(AccessError, 'not on APIdaze'):
                self.settings.with_context(connect_tool_id=twilio.id)._apidaze_place_call(DESTINATION, secrets.token_urlsafe(32))
            self.client.originate.assert_not_called()

    def test_the_endpoint_must_still_be_approved(self):
        self.row(self.tool)
        self.endpoint.approved = False
        self.assert_refused_before_any_request()

    def test_a_removed_row_stops_the_dial(self):
        row = self.row(self.tool)
        self.settings.originate_call(DESTINATION, idempotency_key=secrets.token_urlsafe(32))
        rec = self.intent()
        nonce = self.client.originate.call_args.args[2]
        sid = str(uuid4())
        rec.sid = sid
        self.assertTrue(rec._dial_authorized())
        row.unlink()
        self.assertFalse(rec._dial_authorized())
        self.client.call.return_value = call_record(sid, nonce, SEAT)
        self.assertEqual(self.intents._callback(
            self.config.id, self.bearer, {'session_id': sid, 'destination_number': nonce}), xml())
        self.assertNotEqual(rec.state, 'dialing')

    def test_no_key_places_nothing_and_a_given_key_is_kept(self):
        self.row(self.tool)
        with self.assertRaisesRegex(UserError, 'phone panel'):
            self.settings.originate_call(DESTINATION)
        with self.assertRaisesRegex(UserError, 'phone panel'):
            self.settings._apidaze_place_call(DESTINATION)
        self.client.originate.assert_not_called()
        key = 'k' * 43
        self.assertEqual(self.settings.originate_call(DESTINATION, idempotency_key=key)['intent_key'], key)
        self.settings.originate_call(DESTINATION, idempotency_key=key)
        self.assertEqual(self.client.originate.call_count, 1)

    def test_a_key_cannot_move_to_another_line(self):
        second_tool, _config, _endpoint = self.line('Second plan')
        self.row(self.tool, sequence=10)
        row = self.row(second_tool, sequence=20)
        key = 'k' * 43
        self.settings.with_context(connect_tool_id=second_tool.id).originate_call(DESTINATION, idempotency_key=key)
        with self.assertRaises(ValidationError):
            self.settings.originate_call(DESTINATION, idempotency_key=key)
        self.assertEqual(self.client.originate.call_count, 1)
        # The same call read back on its own line stays an answer, not a new call.
        self.settings.with_context(connect_tool_id=second_tool.id).originate_call(DESTINATION, idempotency_key=key)
        self.assertEqual(self.client.originate.call_count, 1)
        # A person who lost every row can still read back the call they placed.
        (row | self.agent.tool_assignment_ids).unlink()
        self.assertEqual(self.settings._apidaze_place_call(DESTINATION, key)['intent_key'], key)
        self.assertEqual(self.client.originate.call_count, 1)

    def test_the_call_row_carries_the_intents_tool(self):
        _twilio, stored = self.twilio_first()
        child = str(uuid4())
        self.settings.with_context(connect_tool_id=self.tool.id).originate_call(DESTINATION, idempotency_key=secrets.token_urlsafe(32))
        rec = self.intent()
        rec.write({'sid': str(uuid4()), 'children': [child], 'state': 'completed'})
        rec._emit()
        channels = self.env['connect.channel'].search([('sid', 'in', [rec.sid, child])])
        self.assertEqual(len(channels), 2)
        self.assertEqual(channels.call.tool_id, rec.tool_id)
        self.assertEqual(rec.tool_id, self.tool)
        self.assertEqual(channels.call.with_user(self.user).line_label, 'First plan')
        self.assertEqual(self.stored(), stored)

    def test_a_row_from_before_the_stamp_is_claimed_on_its_intent(self):
        self.row(self.tool)
        self.settings.originate_call(DESTINATION, idempotency_key=secrets.token_urlsafe(32))
        rec = self.intent()
        call = self.env['connect.call'].create({'apidaze_intent_id': rec.id, 'caller_user': self.user.id})
        self.assertFalse(call.tool_id)
        reader = call.with_user(self.user)
        self.assertEqual(reader._widget_tool(), self.tool)
        self.assertEqual(reader.line_label, 'First plan')
        rec.tool_id = False
        reader.invalidate_recordset()
        self.assertEqual(reader._widget_tool(), self.tool)
        self.assertFalse(call.tool_id)

    def test_a_row_with_no_mark_is_not_claimed(self):
        call = self.env['connect.call'].create({'caller_user': self.user.id})
        self.assertFalse(call._widget_tool_claim())
        self.assertFalse(call.with_user(self.user).line_label)
