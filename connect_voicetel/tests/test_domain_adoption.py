"""Adopt existing call/registration mappings without duplicating carrier lists."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from voiceml.models.sip import SipCredentialListMappingList
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestDomainAdoption(TransactionCase):
    def setUp(self):
        super().setUp()
        self.env['connect.settings'].set_param('voicetel_auto_sync', False)
        self.domain = self.env['connect.voicetel.domain'].with_context(no_voicetel_create=True).create({
            'friendly_name': 'SDK adoption', 'subdomain': 'sdkadoption'})
        self.client = MagicMock()
        self.client.sip.domains.iter.return_value = iter([
            SimpleNamespace(sid='SDexisting', domain_name=self.domain.domain_name)])
        self.reg = self.client.sip.domains.auth.registrations.credential_list_mappings.return_value
        self.calls = self.client.sip.domains.auth.calls.credential_list_mappings.return_value
        for handle in (self.reg, self.calls):
            handle.list.return_value = SipCredentialListMappingList.model_validate({
                'contents': [{'sid': 'CLexisting'}]})
        self.client.sip.credential_lists.credentials.return_value.list.return_value = {'credentials': []}

    def test_contents_mapping_adopts_existing_list_without_remote_creates(self):
        with patch.object(type(self.domain), 'update_voicetel_domain'):
            self.domain._import_existing_domain_by_name(self.client)
        self.assertEqual(self.domain.sid, 'SDexisting')
        self.assertEqual(self.domain.cred_list_sid, 'CLexisting')
        self.client.sip.credential_lists.create.assert_not_called()
        self.reg.create.assert_not_called()
        self.calls.create.assert_not_called()
        self.client.sip.credential_lists.credentials.return_value.create.assert_not_called()

    def test_incompatible_auth_mappings_refuse_new_list_or_mapping(self):
        self.calls.list.return_value = {'contents': [{'sid': 'CLdifferent'}]}
        with self.assertRaises(ValidationError):
            self.domain._import_existing_domain_by_name(self.client)
        self.client.sip.credential_lists.create.assert_not_called()
        self.reg.create.assert_not_called()
        self.calls.create.assert_not_called()

    def test_unknown_credential_inventory_is_reported_without_creating_credentials(self):
        self.client.sip.credential_lists.credentials.return_value.list.return_value = {'unexpected': []}
        with self.assertRaises(ValidationError), patch.object(type(self.domain), 'update_voicetel_domain'):
            self.domain._import_existing_domain_by_name(self.client)
        self.client.sip.credential_lists.create.assert_not_called()
        self.client.sip.credential_lists.credentials.return_value.create.assert_not_called()

    def test_failed_user_does_not_undo_passwords_already_sent(self):
        User = type(self.env['connect.user'])
        users = []
        for login in ('adoptone', 'adopttwo'):
            with patch.object(User, '_voicetel_create_sip_account', return_value='CR' + login):
                users.append(self.env['connect.user'].with_context(no_clear_cache=True).create({
                    'user': new_test_user(self.env, login=login, groups='base.group_user,connect.group_user').id,
                    'voicetel_sip_enabled': True,
                    'voicetel_username': login,
                    'voicetel_domain': self.domain.id,
                }))
                users[-1].with_context(skip_voicetel_sync=True).voicetel_password = 'old-' + login
        self.client.sip.credential_lists.credentials.return_value.list.return_value = {
            'credentials': [{'sid': 'CRone', 'username': 'adoptone'},
                            {'sid': 'CRtwo', 'username': 'adopttwo'}]}
        resource = self.client.sip.credential_lists.credentials.return_value
        sent = {}

        def update(sid, password):
            if sid == 'CRone':
                raise RuntimeError('carrier refused')
            sent[sid] = password

        resource.update.side_effect = update
        Settings = type(self.env['connect.settings'])
        with patch.object(type(self.domain), 'update_voicetel_domain'), \
                patch.object(Settings, 'connect_notify') as notify:
            self.domain._import_existing_domain_by_name(self.client)
        self.assertEqual(sent, {'CRtwo': users[1].voicetel_password})
        self.assertEqual(users[1].voicetel_sid, 'CRtwo')
        self.assertEqual(users[0].voicetel_password, 'old-adoptone')
        notify.assert_called_once()
        self.assertIn('adoptone', notify.call_args.kwargs['message'])
        self.assertNotIn('adopttwo', notify.call_args.kwargs['message'])

    def test_generated_password_survives_a_failed_remote_create(self):
        User = type(self.env['connect.user'])
        with patch.object(User, '_voicetel_create_sip_account', return_value='CRnew'):
            user = self.env['connect.user'].with_context(no_clear_cache=True).create({
                'user': new_test_user(self.env, login='adoptnew', groups='base.group_user,connect.group_user').id,
                'voicetel_sip_enabled': True,
                'voicetel_username': 'adoptnew',
                'voicetel_domain': self.domain.id,
            })
        user.with_context(skip_voicetel_sync=True).voicetel_password = False
        resource = self.client.sip.credential_lists.credentials.return_value
        resource.create.side_effect = RuntimeError('carrier timed out')
        Settings = type(self.env['connect.settings'])
        with patch.object(type(self.domain), 'update_voicetel_domain'), \
                patch.object(Settings, 'connect_notify') as notify:
            self.domain._import_existing_domain_by_name(self.client)
        sent = resource.create.call_args.kwargs['password']
        self.assertTrue(sent)
        self.assertEqual(user.voicetel_password, sent)
        self.assertIn('adoptnew', notify.call_args.kwargs['message'])
