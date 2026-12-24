"""Offline consumer contract checks; not an installed Odoo or shared Vault gate."""
import ast
import importlib.util
from pathlib import Path
import types
import unittest
from unittest.mock import Mock, patch
import requests

ROOT = Path(__file__).resolve().parents[2]


def load(path):
    spec = importlib.util.spec_from_file_location('parameters', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Unavailable(Exception):
    pass


def method(provider, name, namespace):
    path = ROOT / ('connect_' + provider) / 'models' / ('config.py' if provider == 'apidaze' else 'number.py')
    tree = ast.parse(path.read_text())
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)
    node.decorator_list = []
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), 'exec'), namespace)
    return namespace[name]


class ConsumerBoundary(unittest.TestCase):
    def test_actual_consumers_authorize_before_get_and_reject_unresolved_values(self):
        for provider in ('apidaze', 'textable'):
            helper = load(ROOT / ('connect_' + provider) / 'tools/parameters.py')
            client = Mock()
            namespace = dict(credential=helper.credential, UserError=Unavailable, TextableClient=client)
            name = '_resolve_api_secret' if provider == 'apidaze' else '_textable_client'
            call = method(provider, name, namespace)
            params = Mock()
            params.sudo.return_value = params
            settings = Mock()
            settings._textable_base_url.return_value = 'https://synthetic.textable.app'
            record = Mock()
            record.sudo.return_value = record
            record._credential_parameter_key.return_value = 'connect.synthetic.bound.api_key'
            record.env = {'ir.config_parameter': params, 'connect.settings': settings}
            args = (Mock(), Mock()) if provider == 'apidaze' else ()
            authorize = record._authorize_custody if provider == 'apidaze' else record._authorize_credentials
            authorize.side_effect = PermissionError()
            with self.assertRaises(PermissionError):
                call(record, *args)
            params.get_param.assert_not_called()
            authorize.side_effect = None
            for value in (None, False, '', ' ', 'vault://x', 'encrypted://x', 'base64://x', 'secret\n'):
                params.get_param.return_value = value
                with self.assertRaises(Unavailable):
                    call(record, *args)
                client.assert_not_called()
            params.get_param.side_effect = RuntimeError('secret exception')
            with self.assertRaises(Unavailable) as caught:
                call(record, *args)
            self.assertNotIn('secret exception', str(caught.exception))
            params.get_param.side_effect = None
            params.get_param.return_value = 'synthetic-token'
            result = call(record, *args)
            if provider == 'apidaze':
                self.assertEqual(result, 'synthetic-token')
            else:
                client.assert_called_once_with('https://synthetic.textable.app', 'synthetic-token', 'synthetic-token')

    def test_scoped_parameters_construct_real_provider_requests(self):
        for provider in ('apidaze', 'textable'):
            module = ROOT / ('connect_' + provider)
            helper = load(module / 'tools/parameters.py')
            transport = load(module / ('tools/client.py' if provider == 'apidaze' else 'tools/textable_client.py'))
            namespace = dict(credential=helper.credential, parameter_key=helper.parameter_key,
                             UserError=Unavailable,
                             TextableClient=getattr(transport, 'TextableClient', None))
            resolve = method(provider, '_resolve_api_secret' if provider == 'apidaze' else '_textable_client', namespace)
            key_method = method(provider, '_credential_parameter_key', namespace)
            params, settings = Mock(), Mock()
            params.sudo.return_value = params
            settings._textable_base_url.return_value = 'https://synthetic.textable.app'
            values, requests_seen = {}, []
            params.get_param.side_effect = values.get
            def send(session, request, **kwargs):
                requests_seen.append(request)
                response = requests.Response()
                response.status_code = 200
                response._content = b'{}'
                response._content_consumed = True
                return response
            for company in (1, 2):
                record = Mock()
                record.id = 7
                record.company_id.id = company
                record.api_key = 'synthetic-app'
                record.customer_identity = 'synthetic-customer'
                record.phone_number = '+12025550100'
                record.textable_user_id = 'synthetic-account'
                record.sudo.return_value = record
                record.env = {'ir.config_parameter': params, 'connect.settings': settings}
                record._credential_parameter_key = types.MethodType(key_method, record)
                endpoint = types.SimpleNamespace(id=3, identity='+12025550100', endpoint_type='number', caller_id='+12025550101')
                owner = types.SimpleNamespace(id=4)
                token = 'synthetic-token-%s' % company
                if provider == 'apidaze':
                    values[key_method(record, endpoint, owner)] = token
                    client = transport.Client('synthetic-app', resolve(record, endpoint, owner))
                else:
                    values[key_method(record, 'account_uid')] = 'synthetic-account'
                    values[key_method(record, 'api_key')] = token
                    client = resolve(record)
                with patch.object(requests.Session, 'send', send):
                    if provider == 'apidaze':
                        client.originate(endpoint.identity, endpoint.caller_id, 'n' * 43, 'US-EAST', 'number')
                    else:
                        client.send(record.phone_number, '+12025550102', 'Synthetic message')
            self.assertEqual(len(requests_seen), 2)
            for index, request in enumerate(requests_seen, 1):
                if provider == 'apidaze':
                    self.assertIn('api_secret=synthetic-token-%s' % index, request.url)
                else:
                    self.assertEqual(request.headers['Authorization'], 'Bearer synthetic-account:synthetic-token-%s' % index)

    def test_upgrade_hooks_preserve_schema_without_reading_values(self):
        for version in ('19.0.1.0.3', '19.0.1.0.4'):
            directory = ROOT / 'connect_textable/migrations' / version
            before, after = load(directory / 'pre-migrate.py'), load(directory / 'post-migrate.py')
            for columns in ([], ['api_key'], list(before.LEGACY_COLUMNS),
                            ['connect_legacy_' + c for c in before.LEGACY_COLUMNS]):
                cursor = Mock()
                cursor.fetchall.return_value = [(c,) for c in columns]
                before.migrate(cursor, '19.0.1.0.2')
                calls = cursor.execute.call_args_list
                self.assertIn('information_schema.columns', calls[0].args[0])
                self.assertEqual([call.args[0] for call in calls[1:]], [
                    'ALTER TABLE connect_textable_number RENAME COLUMN ' + c + ' TO connect_legacy_' + c
                    for c in before.LEGACY_COLUMNS if c in columns])
                cursor.reset_mock()
                after.migrate(cursor, '19.0.1.0.2')
                self.assertEqual(cursor.mock_calls, [])
            cursor = Mock()
            cursor.fetchall.return_value = [('api_key',), ('connect_legacy_api_key',)]
            with self.assertRaisesRegex(RuntimeError, 'conflicting legacy columns'):
                before.migrate(cursor, '19.0.1.0.3')
            self.assertEqual(cursor.execute.call_count, 1)

    def test_base_dependencies_and_no_optional_adapter_code(self):
        for provider in ('apidaze', 'textable'):
            module = ROOT / ('connect_' + provider)
            self.assertFalse((ROOT / ('connect_' + provider + '_vault')).exists())
            manifest = ast.literal_eval((module / '__manifest__.py').read_text())
            self.assertEqual(
                manifest['depends'],
                ['connect', 'sms_twilio', 'phone_validation'] if provider == 'textable' else ['connect'])
            for path in (module / 'models').glob('*.py'):
                source = path.read_text()
                for forbidden in ('vault.adapter', 'vault.token', '_textable_vault_', 'credential_ref'):
                    self.assertNotIn(forbidden, source)


if __name__ == '__main__':
    unittest.main()
