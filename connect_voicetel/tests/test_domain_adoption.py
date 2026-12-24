"""Adopt existing call/registration mappings without duplicating carrier lists."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from voiceml.models.sip import SipCredentialListMappingList
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged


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
