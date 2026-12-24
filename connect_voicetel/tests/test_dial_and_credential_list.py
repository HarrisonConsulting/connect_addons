# -*- coding: utf-8 -*-
"""Outgoing <Dial> carries answerOnBridge, and the credential list is named
after the caller ID number and shared between domains."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree as ET

from odoo.exceptions import ValidationError
from odoo.tests import tagged

from .common import VoiceTelTestCommon


def _credential_list(sid, name):
    return SimpleNamespace(sid=sid, friendly_name=name)


@tagged('post_install', '-at_install')
class TestOutgoingDialAndCredentialList(VoiceTelTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Settings = cls.env['connect.settings']
        cls.Domain = cls.env['connect.voicetel.domain']
        cls.env['connect.voicetel.outgoing_callerid'].search([]).write(
            {'is_default': False})
        cls.env['connect.voicetel.outgoing_callerid'].create({
            'friendly_name': 'Main', 'number': '+14845550178',
            'callerid_type': 'number', 'sid': 'PN14845550178',
            'is_default': True})
        cls.domain = cls.Domain.with_context(no_voicetel_create=True).create({
            'friendly_name': 'cl-test', 'subdomain': 'cltest',
            'sid': 'SD' + '1' * 32, 'cred_list_sid': 'CL' + '1' * 32,
            'delete_protection': False})

    def test_external_route_dial_answers_on_bridge(self):
        xml = self.Settings.voicetel_external_call_route(
            '+14345550137', '+14845550178', 'https://x/status')
        dial = ET.fromstring(xml).find('Dial')
        self.assertEqual(dial.get('answerOnBridge'), 'true')
        self.assertEqual(dial.get('callerId'), '+14845550178')
        self.assertEqual(dial.find('Number').text, '+14345550137')

    def test_originate_external_dial_keeps_its_attributes_and_answers_on_bridge(self):
        request = {'Caller': 'x', 'forward_to': '+14345550137'}
        with patch.object(type(self.env['connect.user']), 'get_user_by_uri',
                          return_value=self.env['connect.user']):
            response = self.Domain.originate_external_call(
                '+14345550137', request)
        dial = ET.fromstring(str(response)).find('Dial')
        self.assertEqual(dial.get('answerOnBridge'), 'true')
        self.assertEqual(dial.get('timeout'), '60')
        self.assertEqual(dial.get('callerId'), '+14845550178')

    def test_new_domain_reuses_the_list_named_after_the_number(self):
        client = MagicMock()
        client.sip.credential_lists.list.return_value = SimpleNamespace(
            credential_lists=[_credential_list('CL' + '9' * 32, '+14845550178')])
        found = self.domain._voicetel_credential_list(client, 'SD' + '1' * 32)
        self.assertEqual(found.sid, 'CL' + '9' * 32)
        client.sip.credential_lists.create.assert_not_called()

    def test_new_list_is_named_after_the_number(self):
        client = MagicMock()
        client.sip.credential_lists.list.return_value = SimpleNamespace(
            credential_lists=[])
        self.domain._voicetel_credential_list(client, 'SD' + '1' * 32)
        client.sip.credential_lists.create.assert_called_once_with(
            friendly_name='+14845550178')

    def test_placeholder_name_is_renamed_to_the_number(self):
        client = MagicMock()
        client.sip.credential_lists.fetch.return_value = _credential_list(
            self.domain.cred_list_sid, self.domain.sid)
        self.domain._voicetel_sync_credential_list_name(client)
        client.sip.credential_lists.update.assert_called_once_with(
            self.domain.cred_list_sid, friendly_name='+14845550178')

    def test_name_set_by_hand_is_not_renamed(self):
        client = MagicMock()
        client.sip.credential_lists.fetch.return_value = _credential_list(
            self.domain.cred_list_sid, 'Front desk')
        self.domain._voicetel_sync_credential_list_name(client)
        client.sip.credential_lists.update.assert_not_called()

    def _unlink_client(self, remote_domain_sids=()):
        client = MagicMock()
        client.sip.domains.iter.return_value = [
            SimpleNamespace(sid=sid) for sid in remote_domain_sids]
        mapped = SimpleNamespace(sid=self.domain.cred_list_sid)
        scope = client.sip.domains.auth
        for kind in (scope.registrations, scope.calls):
            kind.credential_list_mappings.return_value.list.return_value = SimpleNamespace(
                credential_list_mappings=[mapped])
        return client

    def _contents_answer(self, *sids):
        """The answer as the carrier gives it: a ``contents`` key the SDK does not map,
        passed through the SDK's own parsing."""
        from voiceml.models.sip import SipCredentialListMappingList
        return SipCredentialListMappingList.model_validate({'contents': [
            {'sid': sid, 'friendly_name': 'x', 'account_sid': 'AC1',
             'date_created': None, 'date_updated': None} for sid in sids]})

    def _unlink(self, client, domain=None):
        domain = domain or self.domain
        with patch.object(type(self.Settings), 'get_voicetel_client', return_value=client), \
                patch.object(type(self.Settings), 'get_param', return_value=True):
            domain.unlink()

    def test_unlink_deletes_the_list_when_nothing_else_maps_it(self):
        client = self._unlink_client()
        self._unlink(client)
        client.sip.domains.delete.assert_called_once()
        client.sip.credential_lists.delete.assert_called_once_with('CL' + '1' * 32)

    def test_unlink_keeps_the_list_a_local_domain_still_uses(self):
        other = self.Domain.with_context(no_voicetel_create=True).create({
            'friendly_name': 'cl-other', 'subdomain': 'clother',
            'sid': 'SD' + '2' * 32, 'cred_list_sid': 'CL' + '1' * 32})
        # Compute its stored name now, before the unlink patches every setting to True.
        self.env.flush_all()
        client = self._unlink_client()
        self._unlink(client)
        client.sip.domains.delete.assert_called_once()
        client.sip.credential_lists.delete.assert_not_called()
        self.assertTrue(other.exists())

    def test_unlink_keeps_the_list_a_remote_domain_still_maps(self):
        client = self._unlink_client(remote_domain_sids=['SD' + '8' * 32])
        self._unlink(client)
        client.sip.domains.delete.assert_called_once()
        client.sip.credential_lists.delete.assert_not_called()

    def test_failed_list_delete_does_not_undo_the_domain_delete(self):
        client = self._unlink_client()
        client.sip.credential_lists.delete.side_effect = Exception('boom')
        self._unlink(client)
        client.sip.domains.delete.assert_called_once()

    def test_refused_unlink_makes_no_remote_call(self):
        self.domain.delete_protection = True
        client = self._unlink_client()
        with self.assertRaises(ValidationError):
            self._unlink(client)
        client.sip.domains.delete.assert_not_called()

    def test_a_contents_answer_is_read_as_mapped_lists(self):
        from odoo.addons.connect_voicetel.models.domain import _mapped_list_sids
        for listing, sids in (
                (self._contents_answer('CLa', 'CLb'), ['CLa', 'CLb']),
                (SimpleNamespace(credential_list_mappings=[SimpleNamespace(sid='CLc')]), ['CLc']),
                (SimpleNamespace(credential_list_mappings=[]), [])):
            resource = MagicMock()
            resource.list.return_value = listing
            self.assertEqual(_mapped_list_sids(resource), sids)

    def test_unlink_keeps_a_list_a_remote_domain_maps_when_the_carrier_answers_contents(self):
        client = self._unlink_client(remote_domain_sids=['SD' + '8' * 32])
        for kind in (client.sip.domains.auth.registrations, client.sip.domains.auth.calls):
            kind.credential_list_mappings.return_value.list.return_value = \
                self._contents_answer(self.domain.cred_list_sid)
        self._unlink(client)
        client.sip.domains.delete.assert_called_once()
        client.sip.credential_lists.delete.assert_not_called()

    def test_adopting_a_domain_keeps_the_list_the_carrier_already_maps(self):
        client = MagicMock()
        client.sip.domains.iter.return_value = [SimpleNamespace(
            sid='SD' + '7' * 32, domain_name=self.domain.domain_name)]
        for kind in (client.sip.domains.auth.registrations, client.sip.domains.auth.calls):
            kind.credential_list_mappings.return_value.list.return_value = \
                self._contents_answer('CL' + '6' * 32)
        client.sip.credential_lists.credentials.return_value.list.return_value = {'credentials': []}
        with patch.object(type(self.Domain), 'update_voicetel_domain'):
            self.domain._import_existing_domain_by_name(client)
        self.assertEqual(self.domain.cred_list_sid, 'CL' + '6' * 32)
        client.sip.credential_lists.create.assert_not_called()
        for kind in (client.sip.domains.auth.registrations, client.sip.domains.auth.calls):
            kind.credential_list_mappings.return_value.create.assert_not_called()
