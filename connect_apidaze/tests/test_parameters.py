import json
from unittest.mock import call, patch
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.exceptions import AccessError, UserError

from ..tools.parameters import credential, parameter_key
from .fixtures import DESTINATION, live_carrier, call_record, make_endpoint


@tagged('post_install', '-at_install')
class TestParameterCredentials(TransactionCase):
    def setUp(self):
        super().setUp()
        live_carrier(self)
        self.owner = new_test_user(self.env, login='apidaze_vault_owner',
                                  groups='base.group_user,connect.group_user')
        connect_user = self.env['connect.user'].create({'user': self.owner.id})
        tool = self.env['connect.tool'].create({'name': 'Custody test', 'adapter': 'apidaze',
                                               'company_id': self.env.company.id})
        self.env['connect.user.tool'].create({'user_id': connect_user.id, 'tool_id': tool.id, 'use': 'voice'})
        self.config = self.env['connect.apidaze.config'].create({
            'name': 'Custody test', 'tool_id': tool.id, 'company_id': self.env.company.id,
            'enabled': True, 'script_readback_hash': '0' * 64, 'callback_hash': '0' * 64})
        self.endpoint = make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': self.owner.id, 'endpoint_type': 'sipaccount',
            'identity': 'owner7909@sip.connect.invalid', 'caller_id': '+12025555073', 'approved': True})
        # Calling is turned on only once a SIP phone exists on the plan.
        self.config._turn_on_dialing()
        self.config = self.config.with_user(self.owner).sudo()
        self.reads = [call(parameter_key(self.config.customer_identity, 'api_key')),
                      call(parameter_key(self.config.customer_identity, 'secret'))]

    def patch_param(self, **kwargs):
        return patch.object(type(self.env['ir.config_parameter']), 'get_param', **kwargs)

    def test_a_plain_resolved_value_passes_and_an_unresolved_one_never_does(self):
        self.assertEqual(credential('synthetic-secret'), 'synthetic-secret')
        for value in (False, None, '', ' ', 'x\n', 'vault:x', 'vault://x', 'encrypted://x',
                      'base64://x', 'a' * 4097, 7):
            with self.assertRaises(ValueError):
                credential(value)

    def test_parameter_key_names_the_two_suffixes_and_nothing_else(self):
        self.assertEqual(parameter_key('c', 'api_key'), 'connect.apidaze.c.api_key')
        self.assertEqual(parameter_key('c', 'secret'), 'connect.apidaze.c.secret')
        with self.assertRaises(ValueError):
            parameter_key('c', 'api_secret')

    def test_parameter_contract_and_revocation_before_read(self):
        with self.patch_param(return_value='synthetic-value') as read:
            self.assertEqual(self.config._credentials(), ('synthetic-value', 'synthetic-value'))
            self.assertEqual(read.call_args_list, self.reads)
            read.reset_mock()
            self.config._client(self.endpoint, self.owner)
            self.assertEqual(read.call_args_list, self.reads)
            read.reset_mock()
            self.endpoint.approved = False
            with self.assertRaises(AccessError):
                self.config._client(self.endpoint, self.owner)
            read.assert_not_called()
            # Cleanup remains available after revocation on the same binding.
            self.config._client(self.endpoint, self.owner, allow_disabled=True)
            self.assertEqual(read.call_args_list, self.reads)

    def test_missing_unresolved_and_unavailable_config(self):
        for value in (False, '', 'vault://x', 'encrypted://x', 'base64://x'):
            with self.patch_param(return_value=value):
                with self.assertRaises(UserError):
                    self.config._credentials()
        with self.patch_param(side_effect=RuntimeError('SECRET')):
            with self.assertRaisesRegex(UserError, '^APIdaze credentials unavailable') as caught:
                self.config._credentials()
            self.assertNotIn('SECRET', str(caught.exception))

    def test_one_missing_half_refuses(self):
        keys = {self.reads[0].args[0]: 'synthetic-value'}
        with self.patch_param(side_effect=keys.get):
            with self.assertRaises(UserError):
                self.config._credentials()

    def test_wrong_owner_and_company_denied_before_read(self):
        other = new_test_user(self.env, login='apidaze_parameter_other', groups='base.group_user')
        with self.patch_param() as read:
            with self.assertRaises(AccessError):
                self.config.sudo()._client(self.endpoint, other, allow_disabled=True)
            with self.assertRaises(AccessError):
                self.config.with_user(other).sudo()._client(self.endpoint, self.owner)
            self.owner.active = False
            with self.assertRaises(AccessError):
                self.config.sudo()._client(self.endpoint, self.owner)
            read.assert_not_called()

    def test_foreign_company_endpoint_denied_before_read(self):
        company = self.env['res.company'].create({'name': 'Foreign APIdaze binding'})
        tool = self.env['connect.tool'].create({'name': 'Foreign tool', 'adapter': 'apidaze',
                                               'company_id': company.id})
        config = self.env['connect.apidaze.config'].create({
            'name': 'Foreign config', 'company_id': company.id, 'tool_id': tool.id})
        with self.patch_param() as read:
            with self.assertRaises(AccessError):
                config.with_user(self.owner).sudo()._client(self.endpoint, self.owner, allow_disabled=True)
            # No credential is read. Other modules read their own settings while the error is raised.
            self.assertEqual([one for one in read.call_args_list if str(one.args[0]).startswith('connect.apidaze.')], [])

    def test_real_client_uses_configured_credentials(self):
        from requests import Response
        parameters = self.env['ir.config_parameter'].sudo()
        parameters.set_param(self.reads[0].args[0], 'synthetic-app')
        parameters.set_param(self.reads[1].args[0], 'synthetic-secret')
        response = Response()
        response.status_code = 200
        response._content = b'{}'
        response._content_consumed = True
        with patch('requests.sessions.Session.send', return_value=response) as send:
            self.config._client(self.endpoint, self.owner).originate(
                self.endpoint.identity, self.endpoint.caller_id, 'n' * 43, 'US-EAST')
        request = send.call_args.args[0]
        self.assertIn('/synthetic-app/', request.url)
        self.assertIn('api_secret=synthetic-secret', request.url)
        self.assertEqual(json.loads(request.body)['call_from'], self.endpoint.caller_id[1:])

    def test_wrong_caller_denied_before_custody(self):
        from datetime import timedelta
        from odoo import fields
        from odoo.exceptions import ValidationError
        self.env['connect.apidaze.intent'].create({
            'key': 'v' * 43, 'endpoint_id': self.endpoint.id, 'company_id': self.env.company.id,
            'user_id': self.owner.id, 'config_id': self.config.id,
            'endpoint': self.endpoint.identity,
            'caller': self.endpoint.caller_id, 'destination': DESTINATION,
            'duration_limit': 60, 'nonce_hash': '0' * 64,
            'expires': fields.Datetime.now() + timedelta(seconds=60)})
        with self.patch_param() as select:
            with self.assertRaises(ValidationError):
                self.endpoint.write({'caller_id': '+12025550199'})
            # Simulate out-of-band corruption as well as the normal write guard.
            self.env.cr.execute('UPDATE connect_apidaze_endpoint SET caller_id=%s WHERE id=%s',
                                ['+12025550199', self.endpoint.id])
            self.endpoint.invalidate_recordset()
            with self.assertRaises(AccessError):
                self.config._client(self.endpoint, self.owner, allow_disabled=True)
            select.assert_not_called()

    def test_callback_authentication_and_revocation_precede_credential_use(self):
        from datetime import timedelta
        from uuid import uuid4
        from odoo import fields
        from ..tools.client import Client
        from ..tools.policy import digest, xml
        bearer, nonce, sid = 'b' * 43, 'n' * 43, str(uuid4())
        self.config.write({'callback_hash': digest(bearer), 'script_readback_hash': digest(bearer)})
        model = self.env['connect.apidaze.intent']
        intent = model.create({
            'key': 'c' * 43, 'endpoint_id': self.endpoint.id, 'company_id': self.env.company.id,
            'user_id': self.owner.id, 'config_id': self.config.id,
            'endpoint': self.endpoint.identity,
            'caller': self.endpoint.caller_id, 'destination': DESTINATION,
            'duration_limit': 60, 'nonce_hash': digest(nonce),
            'expires': fields.Datetime.now() + timedelta(seconds=60)})
        params = {'session_id': sid, 'destination_number': nonce}
        with patch.object(type(model), '_transaction', lambda rec, operation: operation(rec.env)), \
                self.patch_param(return_value='synthetic-value') as read, \
                patch.object(Client, 'call', return_value=call_record(
                    sid, nonce, self.endpoint.identity)) as get:
            self.assertEqual(model._callback(self.config.id, 'x' * 43, params), xml())
            self.assertEqual(model._callback(self.config.id, bearer, dict(params, destination_number='x' * 43)), xml())
            read.assert_not_called()
            get.assert_not_called()
            self.endpoint.approved = False
            self.assertEqual(model._callback(self.config.id, bearer, params), xml())
            self.assertEqual(read.call_args_list, self.reads)
            self.assertEqual(intent.sid, sid)
            self.assertNotEqual(intent.state, 'dialing')
