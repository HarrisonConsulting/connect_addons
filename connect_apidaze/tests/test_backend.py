"""Callable Odoo backend acceptance, with provider and commit boundary mocked.

No test provisions an application or places a real call. Real multi-cursor
crash/concurrency validation is a separate clone-only gate (see CLAUDE.md).
"""
from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import uuid4
from xml.etree.ElementTree import fromstring

from odoo import fields
from odoo.http import Response
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from ..tools.client import ProviderError
from ..tools.policy import digest, xml
from .fixtures import CALLER, DESTINATION, SEAT, call_record, child_record, live_carrier, make_endpoint, post_ack
from ..controllers.callback import Callback


@tagged('post_install', '-at_install')
class TestAPIdazeBackend(TransactionCase):
    def setUp(self):
        super().setUp()
        live_carrier(self)
        self.user = new_test_user(self.env, login='apidaze_agent',
                                 groups='base.group_user,connect.group_user')
        self.agent = self.env['connect.user'].create({'user': self.user.id})
        self.tool = self.env['connect.tool'].create({
            'name': 'APIdaze test', 'adapter': 'apidaze', 'company_id': self.env.company.id})
        self.env['connect.user.tool'].create({
            'user_id': self.agent.id, 'tool_id': self.tool.id, 'use': 'voice'})
        self.bearer = 'b' * 43
        self.config = self.env['connect.apidaze.config'].create({
            'name': 'Test app', 'tool_id': self.tool.id, 'company_id': self.env.company.id,
            'callback_hash': digest(self.bearer),
            'script_readback_hash': digest(self.bearer), 'enabled': True})
        self.endpoint = make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': self.user.id,
            'identity': SEAT, 'endpoint_type': 'sipaccount', 'caller_id': CALLER, 'approved': True})
        # Calling is turned on only once a SIP phone exists on the plan.
        self.config._turn_on_dialing()
        self.settings = self.env['connect.settings'].with_user(self.user)
        self.intents = self.env['connect.apidaze.intent']
        self.emit_original = type(self.intents)._emit
        self.key = 'k' * 43
        self.sid, self.child = str(uuid4()), str(uuid4())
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

    def originate(self):
        return self.settings.originate_call(DESTINATION, idempotency_key=self.key)

    def intent(self):
        return self.intents.search([('key', '=', self.key)])

    def callback(self, **overrides):
        """The first fetch. It names the call and, when the call checks out, is told to dial."""
        nonce = self.client.originate.call_args.args[2]
        params = {'session_id': self.sid, 'destination_number': nonce}
        params.update(overrides)
        self.client.call.return_value = call_record(self.sid, nonce, self.endpoint.identity)
        return self.intents._callback(self.config.id, self.bearer, params)

    def dialed(self, **overrides):
        """The script a call dials with: the SIP phone answering is all the first fetch waits for."""
        script = self.callback(**overrides)
        self.assertIn('<dial ', script)
        self.assertNotIn('<bind', script)
        return script

    def test_originate_duplicate_bound_key(self):
        self.assertEqual(self.originate()['state'], 'unknown')
        self.originate()
        self.assertEqual(self.client.originate.call_count, 1)
        with self.assertRaises(ValidationError):
            self.settings._apidaze_place_call('+12025550103', self.key)
        with self.assertRaises(ValidationError):
            self.settings._apidaze_place_call(DESTINATION, 'z' * 43)

    def test_uuidless_post_correlates_only_through_verified_get_and_cleans_up(self):
        self.client.originate.return_value = {'ok': 'acknowledged', 'uuid': str(uuid4()),
                                              'call_uuid': str(uuid4())}
        self.assertEqual(self.originate()['state'], 'unknown')
        self.assertFalse(self.intent().sid)
        nonce = self.client.originate.call_args.args[2]
        params = {'session_id': self.sid, 'destination_number': nonce}
        self.client.call.return_value = call_record(self.sid, 'f' * 43, SEAT)
        self.assertEqual(self.intents._callback(self.config.id, self.bearer, params), xml())
        self.assertFalse(self.intent().sid)
        self.client.call.return_value['dest'] = nonce
        # A verified answer on the SIP phone dials the number at once.
        self.assertIn('<dial ', self.intents._callback(self.config.id, self.bearer, params))
        self.assertEqual(self.intent().sid, self.sid)
        self.assertEqual(self.intent().state, 'dialing')
        self.originate()
        self.client.originate.assert_called_once()
        self.client.call.side_effect = ProviderError('absent')
        self.assertEqual(self.settings._apidaze_end_call(self.key)['state'], 'completed')
        self.client.hangup.assert_called_once_with(self.sid)

        # A verified callback may consume the intent while the POST is
        # still waiting. Its late UUID-less acknowledgment must preserve it.
        self.key = 'z' * 43
        self.sid = str(uuid4())
        self.client.call.side_effect = None
        def post(endpoint, caller, nonce, *args, **kwargs):
            self.client.call.return_value = call_record(self.sid, nonce, self.endpoint.identity)
            script = self.intents._callback(self.config.id, self.bearer,
                {'session_id': self.sid, 'destination_number': nonce})
            self.assertIn('<dial ', script)
            return {'ok': 'acknowledged'}
        self.client.originate.side_effect = post
        self.assertEqual(self.originate()['state'], 'dialing')
        self.assertEqual(self.intent().sid, self.sid)

    def test_timeout_ambiguous_no_retry(self):
        self.client.originate.side_effect = ProviderError('unknown')
        self.assertEqual(self.originate()['state'], 'unknown')
        self.originate()
        self.assertEqual(self.client.originate.call_count, 1)
        self.assertFalse(self.intent().sid)

    def test_anonymous_other_user_wrong_company(self):
        with self.assertRaises(AccessError):
            self.env['connect.settings'].with_user(self.env.ref('base.public_user'))._apidaze_place_call(
                DESTINATION, self.key)
        other = new_test_user(self.env, login='apidaze_other',
                              groups='base.group_user,connect.group_user')
        other_agent = self.env['connect.user'].create({'user': other.id})
        self.env['connect.user.tool'].create({
            'user_id': other_agent.id, 'tool_id': self.tool.id, 'use': 'voice'})
        with self.assertRaises(AccessError):
            self.settings.originate_call(DESTINATION, user=other, idempotency_key=self.key)
        company = self.env['res.company'].create({'name': 'APIdaze foreign'})
        with self.assertRaises(AccessError):
            self.intents.with_user(self.user)._originate(DESTINATION, self.key, company.id)
        self.originate()
        with self.assertRaises(AccessError):
            self.env['connect.settings'].with_user(other)._apidaze_end_call(self.key)

    def test_unknown_cancel_and_revoked_custody_boundary(self):
        with self.assertRaises(AccessError):
            self.settings._apidaze_end_call(self.key)
        self.endpoint.approved = False
        with self.assertRaises(AccessError):
            self.config._authorize_custody(self.endpoint, self.user)
        self.client.originate.assert_not_called()

    def test_bearer_rest_verification_nonce_and_replay(self):
        self.originate()
        nonce = self.client.originate.call_args.args[2]
        self.assertEqual(self.intents._callback(self.config.id, 'x' * 43, {
            'session_id': self.sid, 'destination_number': nonce}), xml())
        self.client.call.assert_not_called()
        self.assertEqual(self.callback(session_id=str(uuid4())), xml())
        self.assertEqual(self.callback(destination_number='x' * 43), xml())
        dial = fromstring(self.dialed()).find('./work/dial')
        self.assertEqual(dial.get('caller-id-number'), self.endpoint.caller_id[1:])
        self.assertEqual(self.callback(), xml())
        self.assertTrue(self.intent().consumed)

    def test_dial_carries_caller_id(self):
        self.assertEqual(xml('+17035550143', 30, '+15555550123'),
                         '<document><work><dial timeout="30" max-call-duration="30" '
                         'caller-id-number="15555550123"><number>17035550143</number></dial>'
                         '<hangup /></work></document>')

    def test_terminal_no_dial(self):
        self.originate()
        self.assertEqual(self.callback(exiting='true'), xml())
        self.assertTrue(self.intent().consumed)

    def test_a_read_with_another_one_time_value_never_dials(self):
        self.originate()
        nonce = self.client.originate.call_args.args[2]
        self.client.call.return_value = call_record(self.sid, 'f' * 43, self.endpoint.identity)
        self.assertEqual(self.intents._callback(self.config.id, self.bearer, {
            'session_id': self.sid, 'destination_number': nonce}), xml())
        self.assertEqual(self.client.call.call_count, 1)
        self.assertFalse(self.intent().consumed)

    def test_expired_unknown_recovers_uuid_without_dial(self):
        self.client.originate.side_effect = ProviderError('unknown')
        self.originate()
        self.intent().expires = fields.Datetime.now() - timedelta(seconds=1)
        self.assertEqual(self.callback(), xml())
        self.assertEqual(self.intent().sid, self.sid)
        self.assertTrue(self.intent().stop)

    def test_cancelled_unknown_recovers_uuid_without_dial(self):
        self.client.originate.side_effect = ProviderError('unknown')
        self.originate()
        self.settings._apidaze_end_call(self.key)
        self.assertEqual(self.callback(), xml())
        self.assertEqual(self.intent().sid, self.sid)
        self.assertEqual(self.intent().state, 'cancel_pending')

    def test_actual_endpoint_revocation(self):
        self.originate()
        self.endpoint.approved = False
        self.assertEqual(self.callback(), xml())
        self.assertEqual(self.client.call.call_count, 1)
        self.assertNotEqual(self.intent().state, 'dialing')

    def test_both_leg_cleanup_and_terminal_redial(self):
        self.originate()
        self.callback()
        self.client.children.side_effect = [[child_record(self.child, self.sid)], []]
        self.client.call.side_effect = ProviderError('absent')
        self.assertEqual(self.settings._apidaze_end_call(self.key)['state'], 'completed')
        self.assertEqual([c.args[0] for c in self.client.hangup.call_args_list], [self.child, self.sid])
        self.assertEqual(self.callback(), xml())
        self.originate()
        self.assertEqual(self.client.originate.call_count, 1)

    def test_cleanup_failure_still_attempts_parent(self):
        self.originate()
        self.callback()
        self.client.children.return_value = [child_record(self.child, self.sid)]
        self.client.hangup.side_effect = [ProviderError('unknown'), None]
        self.assertEqual(self.settings._apidaze_end_call(self.key)['state'], 'cancel_pending')
        self.assertEqual(self.client.hangup.call_count, 2)
        self.assertEqual(self.callback(), xml())

    def test_read_attempts_bounded(self):
        self.originate()
        nonce = self.client.originate.call_args.args[2]
        self.client.call.side_effect = ProviderError('unknown')
        for unused in range(5):
            self.assertEqual(self.intents._callback(self.config.id, self.bearer, {
                'session_id': self.sid, 'destination_number': nonce}), xml())
        self.assertEqual(self.client.call.call_count, 3)
        self.assertFalse(self.intent().consumed)

    def test_reconcile_candidate_cannot_claim_foreign_call(self):
        self.client.originate.side_effect = ProviderError('unknown')
        self.originate()
        self.client.call.return_value = call_record(self.sid, 'foreign' * 8, self.endpoint.identity)
        with self.assertRaises(AccessError):
            self.intents.with_user(self.user)._reconcile(self.key, self.env.company.id, candidate_sid=self.sid)
        self.assertFalse(self.intent().sid)
        self.client.hangup.assert_not_called()

    def test_unassigned_destination_refused_without_provider_request(self):
        self.endpoint.approved = False
        with self.assertRaises(AccessError):
            self.originate()
        self.client.originate.assert_not_called()

    def test_controller_returns_terminal_on_fault_without_logging_url(self):
        from werkzeug.datastructures import MultiDict
        fake = Mock()
        fake.httprequest.args = MultiDict({'session_id': self.sid})
        fake.httprequest.content_length = 0
        fake.httprequest.query_string = b'session_id=test'
        fake.env = {'connect.apidaze.intent': Mock()}
        fake.env['connect.apidaze.intent']._callback.side_effect = RuntimeError('sensitive')
        fake.make_response.side_effect = lambda body, headers: Response(body, headers=headers)
        with patch('odoo.addons.connect_apidaze.controllers.callback.request', fake):
            response = Callback().script(self.config.id, self.bearer)
        self.assertEqual(response.get_data(as_text=True), xml())
        self.assertEqual(response.headers.get('Cache-Control'), 'no-store')

    def test_real_core_ledger_owner_company_children_and_idempotency(self):
        # Both generic processors and their record writes/aggregation run
        # against the paired core database.
        self.settings._apidaze_place_call(DESTINATION, self.key,
                                       'res.users', self.user.id)
        self.dialed()
        rec = self.intent()
        rec.children = [self.child]
        rec.state = 'completed'
        rec._emit()
        rec._emit()
        channels = self.env['connect.channel'].search([('sid', 'in', [self.sid, self.child])])
        self.assertEqual(len(channels), 2)
        self.assertEqual(len(channels.mapped('call')), 1)
        parent = channels.filtered(lambda ch: ch.sid == self.sid)
        child = channels - parent
        self.assertEqual(child.parent_channel, parent)
        self.assertEqual(parent.caller_user, self.user)
        self.assertEqual(parent.apidaze_company_id, self.env.company)
        self.assertEqual(child.technical_direction, 'outbound-dial')
        call = parent.call
        self.assertEqual(call.apidaze_res_model, 'res.users')
        self.assertEqual(call.apidaze_res_id, self.user.id)
        self.assertEqual(call.apidaze_company_id, self.env.company)
        self.assertEqual(call.status, 'completed')
        self.assertEqual(call.duration, rec._clock_seconds())
        self.assertTrue(rec.ledger_done)

    def test_ledger_failure_does_not_erase_cleanup_receipts(self):
        self.originate()
        self.callback()
        self.client.children.return_value = []
        self.client.call.side_effect = ProviderError('absent')
        with patch.object(type(self.intents), '_emit', side_effect=RuntimeError('ledger')):
            result = self.settings._apidaze_end_call(self.key)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(self.intent().cleanup_receipts[self.sid], 'absent')
        self.assertFalse(self.intent().ledger_done)
