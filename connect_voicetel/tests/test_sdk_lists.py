"""Offline checks against real SDK response models and list-only resources."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from voiceml import Client
from voiceml.models.sip import SipCredentialListMappingList

from odoo.tests import BaseCase, tagged

_spec = importlib.util.spec_from_file_location(
    'connect_voicetel_sdk_lists_checks', Path(__file__).parents[1] / 'models' / 'sdk_lists.py')
_sdk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_sdk)


@tagged('post_install', '-at_install')
class TestSdkLists(BaseCase):
    def test_real_mapping_model_preserves_contents_despite_empty_typed_default(self):
        page = SipCredentialListMappingList.model_validate({'contents': [{'sid': 'CLexisting'}]})
        self.assertEqual(page.credential_list_mappings, [])
        self.assertEqual(_sdk.sdk_page_items(page, 'credential_list_mappings')[0].sid, 'CLexisting')

    def test_actual_credentials_resource_uses_list_without_iter_and_reads_all_pages(self):
        client = Client(account_sid='AC' + '0' * 32, api_key='offline-fixture', base_url='https://example.test')
        resource = client.sip.credential_lists.credentials('CLfixture')
        self.assertFalse(hasattr(resource, 'iter'))
        pages = [
            {'credentials': [{'sid': 'CRfirst', 'username': 'first'}], 'next_page_uri': '/next?page=1'},
            {'credentials': [{'sid': 'CRsecond', 'username': 'second'}]},
        ]
        with patch.object(resource._t, 'request', side_effect=pages) as request:
            rows = _sdk.sdk_list(resource, 'credentials')
        self.assertEqual([row.sid for row in rows], ['CRfirst', 'CRsecond'])
        self.assertEqual(request.call_count, 2)
        self.assertTrue(all(call.args[0] == 'GET' for call in request.call_args_list))

    def test_dict_typed_and_contents_envelopes_are_normalized(self):
        for page in ({'credential_list_mappings': [{'sid': 'CLone'}]},
                     {'credential_list_mappings': [], 'contents': [{'sid': 'CLone'}]},
                     SimpleNamespace(credential_list_mappings=[SimpleNamespace(sid='CLone')])):
            with self.subTest(page=page):
                self.assertEqual(_sdk.sdk_page_items(page, 'credential_list_mappings')[0].sid, 'CLone')
        self.assertEqual(_sdk.sdk_page_items({'contents': []}, 'credential_list_mappings'), [])

    def test_unknown_malformed_and_conflicting_collections_refuse_empty_inventory(self):
        for page in ({}, {'contents': 'not-a-list'}, {'contents': [{}]},
                     {'credential_list_mappings': [{'sid': 'CLone'}], 'contents': [{'sid': 'CLtwo'}]}):
            with self.subTest(page=page), self.assertRaises(ValueError):
                _sdk.sdk_page_items(page, 'credential_list_mappings')
        with self.assertRaises(ValueError):
            _sdk.sdk_page_items({'credentials': [{'sid': 'CRone'}]}, 'credentials')

    def test_duplicate_page_or_missing_continuation_returns_no_partial_inventory(self):
        page = {'credentials': [{'sid': 'CRone', 'username': 'one'}], 'next_page_uri': '/next'}
        resource = SimpleNamespace(list=Mock(return_value=page), next_page=Mock(return_value=page))
        with self.assertRaises(ValueError):
            _sdk.sdk_list(resource, 'credentials')
        resource.next_page.return_value = None
        with self.assertRaises(ValueError):
            _sdk.sdk_list(resource, 'credentials')

    def test_sdk_refuses_foreign_origin_pagination_before_any_second_request(self):
        client = Client(account_sid='AC' + '0' * 32, api_key='offline-fixture', base_url='https://example.test')
        resource = client.sip.credential_lists.credentials('CLfixture')
        from voiceml.exceptions import PaginationError
        with patch.object(resource._t, 'request', return_value={
                'credentials': [], 'next_page_uri': 'https://another.test/private'}) as request:
            with self.assertRaises(PaginationError):
                _sdk.sdk_list(resource, 'credentials')
        request.assert_called_once()

