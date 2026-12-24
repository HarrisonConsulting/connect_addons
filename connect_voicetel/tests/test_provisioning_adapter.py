# -*- coding: utf-8 -*-
"""connect.voicetel.provisioning against fake HTTP. No carrier is called."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

from odoo.api import Environment
from odoo.exceptions import ValidationError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from .common import VoiceTelTestCommon
from .test_rest_client import FakeVoiceTel

KEY = 'rest-key-0123456789'
REST_PARAMETER = 'connect_voicetel.rest_api_key'
REQUEST_KEY = 'a1' * 40
SETTINGS_LOGGER = 'odoo.addons.connect_voicetel.models.settings'


def success(data):
    return {'status': 'success', 'data': data}


def error(code, message):
    return {'status': 'error', 'error': {'code': code, 'message': message}}


@tagged('post_install', '-at_install')
class TestVoiceTelProvisioningAdapter(VoiceTelTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.settings = cls.env['connect.settings'].sudo()
        cls.icp = cls.env['ir.config_parameter'].sudo()
        cls.icp.set_param(REST_PARAMETER, KEY)
        cls.settings.set_param('voicetel_auto_sync', False)
        cls.adapter = cls.env['connect.voicetel.provisioning']

    def setUp(self):
        super().setUp()
        self.fake = FakeVoiceTel()

    def _run(self, method, *args, **kwargs):
        with self.fake.patch():
            result = getattr(self.adapter, method)(*args, **kwargs)
        return result

    def _execute(self, action, payload, key=REQUEST_KEY):
        return self._run('execute', self.env.company.id, action, payload, key)

    # -- capabilities and search ------------------------------------------

    def test_capabilities_are_ready_only_with_the_key(self):
        caps = self.adapter.capabilities(self.env.company.id)
        self.assertTrue(caps['ready'])
        self.assertIsNone(caps['not_ready_reason'])
        self.assertEqual(caps['idempotent_actions'], ['order', 'attach'])
        self.assertFalse(caps['manual'])
        for name in ('search', 'preview', 'order', 'release', 'brand', 'campaign', 'attach',
                     'status', 'extension'):
            self.assertTrue(caps[name], name)
        self.icp.set_param(REST_PARAMETER, False)
        caps = self.adapter.capabilities(self.env.company.id)
        self.assertFalse(caps['ready'])
        self.assertTrue(caps['not_ready_reason'])

    def test_the_search_mask_comes_from_the_area_code(self):
        from ..models.provisioning import _tn_mask
        self.assertEqual(_tn_mask('312'), '312')
        self.assertEqual(_tn_mask('(312)'), '312')
        self.assertEqual(_tn_mask('+1 312'), '312')
        self.assertIsNone(_tn_mask('112'))
        self.assertIsNone(_tn_mask('31'))
        self.assertIsNone(_tn_mask('abc'))

    def test_search_parses_inventory_to_e164(self):
        self.fake.reply(200, success({'numbers': [
            {'number': '3125550101', 'province': 'IL', 'rateCenter': 'CHICAGO', 'city': 'Chicago',
             'lata': '358'},
            {'number': 'garbage'},
        ]}))
        result = self._run('search', self.env.company.id, '312', 5)
        self.assertTrue(result['ok'])
        self.assertEqual(result['data']['numbers'], [
            {'e164': '+13125550101', 'city': 'Chicago', 'region': 'IL', 'rate_center': 'CHICAGO'}])
        call = self.fake.calls[0]
        self.assertEqual((call['method'], call['url']), ('GET', 'https://api.voicetel.com/v2.2/inventory'))
        self.assertEqual(call['params'], {'tnMask': '312', 'quantity': 5})
        self.assertEqual(call['headers']['Authorization'], 'Bearer ' + KEY)

    def test_search_with_a_bad_area_code_makes_no_call(self):
        result = self._run('search', self.env.company.id, '12')
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_code'], 'invalid_area_code')
        self.assertEqual(self.fake.calls, [])

    def test_search_without_the_key_makes_no_call(self):
        self.icp.set_param(REST_PARAMETER, False)
        result = self._run('search', self.env.company.id, '312')
        self.assertEqual((result['ok'], result['error_code'], result['retryable']),
                         (False, 'no_key', True))
        self.assertEqual(self.fake.calls, [])

    # -- orders -----------------------------------------------------------

    def test_order_201_gives_the_charged_price_and_sends_the_idempotency_key(self):
        self.fake.reply(201, success({
            'amountCharged': '1.50', 'numbersOrdered': ['3125550101'], 'orderId': '7701',
            'failed': []}))
        result = self._execute('order', {'numbers': ['+13125550101'], 'route': 'voiceml'})
        self.assertTrue(result['ok'])
        self.assertEqual((result['state'], result['final']), ('done', True))
        self.assertEqual((result['price'], result['currency'], result['price_stated_by']),
                         (1.5, 'USD', 'carrier'))
        self.assertEqual(result['carrier_ref'], '7701')
        self.assertEqual(result['data']['numbers_ordered'], ['+13125550101'])
        self.assertEqual(len(self.fake.calls), 1)
        call = self.fake.calls[0]
        self.assertEqual((call['method'], call['url']), ('POST', 'https://api.voicetel.com/v2.2/orders'))
        self.assertEqual(call['json'], {'numbers': [{'number': '3125550101', 'route': 6}]})
        self.assertEqual(call['headers']['Idempotency-Key'], REQUEST_KEY[:64])
        self.assertEqual(len(call['headers']['Idempotency-Key']), 64)
        self.assertEqual(call['headers']['Authorization'], 'Bearer ' + KEY)
        self.assertNotIn(KEY, str(result))

    def test_a_partial_order_is_not_ok_and_keeps_the_charge(self):
        self.fake.reply(201, success({
            'amountCharged': 1.5, 'numbersOrdered': ['3125550101'], 'orderId': '7702',
            'failed': [{'number': '3125550102', 'reason': 'no longer available'}]}))
        result = self._execute('order', {'numbers': ['+13125550101', '+13125550102']})
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_code'], 'partial_failure')
        self.assertEqual(result['price'], 1.5)
        self.assertFalse(result['retryable'])
        self.assertEqual(result['data']['failed'], [
            {'e164': '3125550102', 'reason': 'no longer available'}])
        self.assertIn('no longer available', result['detail'])

    def test_order_refused_for_balance_is_retryable(self):
        self.fake.reply(402, error(402, 'Insufficient balance'))
        result = self._execute('order', {'numbers': ['+13125550101']})
        self.assertFalse(result['ok'])
        self.assertTrue(result['retryable'])
        self.assertEqual(result['error_code'], '402')
        self.assertIsNone(result['price'])

    def test_a_502_on_an_order_is_retryable_and_no_answer_leaves_the_outcome_unknown(self):
        self.fake.reply(502, error(502, 'network refused'))
        self.assertTrue(self._execute('order', {'numbers': ['+13125550101']})['retryable'])
        self.fake.fail(requests.Timeout('read timed out'))
        result = self._execute('order', {'numbers': ['+13125550101']})
        self.assertEqual(result['error_code'], 'outcome_unknown')
        self.assertFalse(result['retryable'])
        self.assertEqual(result['data']['carrier_code'], 'network')

    def test_a_redirect_or_a_5xx_on_an_order_or_an_attach_leaves_the_outcome_unknown(self):
        for status in (302, 500, 503):
            self.fake.reply(status, error(status, 'unexpected'))
            result = self._execute('order', {'numbers': ['+13125550101']})
            self.assertEqual((result['error_code'], result['retryable']), ('outcome_unknown', False))
            self.assertEqual(result['data']['http_status'], status)
        self.fake.reply(500, error(500, 'unexpected'))
        result = self._execute('attach', {'e164': '+13125550101', 'campaign_id': 'C123456'})
        self.assertEqual(result['error_code'], 'outcome_unknown')
        self.fake.reply(404, error(404, 'no such campaign'))
        result = self._execute('attach', {'e164': '+13125550101', 'campaign_id': 'C123456'})
        self.assertEqual(result['error_code'], '404')

    def test_an_invalid_order_or_key_makes_no_call(self):
        for payload in ({'numbers': []}, {'numbers': ['+442071234567']},
                        {'numbers': ['+13125550101'], 'route': 'nope'},
                        {'numbers': ['+13125550101'], 'route': 'did'}):
            self.assertEqual(self._execute('order', payload)['error_code'], 'invalid_numbers')
            self.assertEqual(self.adapter.quote(self.env.company.id, 'order', payload)['error_code'],
                             'invalid_numbers')
        self.assertEqual(self._execute(
            'order', {'numbers': ['+13125550101']}, key='bad key')['error_code'], 'invalid_request_key')
        self.assertEqual(self._execute('sms_enable', {})['error_code'], 'unsupported_action')
        self.assertEqual(self.fake.calls, [])

    def test_quote_makes_no_call_except_for_a_campaign(self):
        order = self.adapter.quote(self.env.company.id, 'order', {'numbers': ['+13125550101']})
        self.assertTrue(order['ok'])
        self.assertIsNone(order['price'])
        self.assertEqual(order['price_stated_by'], 'unknown')
        self.assertTrue(self.adapter.quote(self.env.company.id, 'brand_submit', {})['ok'])
        self.assertEqual(self.fake.calls, [])

    # -- release ----------------------------------------------------------

    def test_release_204_is_done(self):
        self.fake.reply(204, None)
        result = self._execute('release', {'e164': '+13125550101'})
        self.assertTrue(result['ok'])
        self.assertEqual((result['state'], result['final']), ('done', True))
        call = self.fake.calls[0]
        self.assertEqual((call['method'], call['url']),
                         ('POST', 'https://api.voicetel.com/v2.2/numbers/3125550101/release'))
        self.assertEqual(call['headers']['Idempotency-Key'], REQUEST_KEY[:64])

    def test_release_409_while_porting_is_not_retryable(self):
        self.fake.reply(409, error(409, 'Failed or currently porting'))
        result = self._execute('release', {'e164': '+13125550101'})
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_code'], '409')
        self.assertFalse(result['retryable'])

    def test_a_number_cannot_inject_into_the_path(self):
        result = self._execute('release', {'e164': '+13125550101/../../account'})
        self.assertEqual(result['error_code'], 'invalid_number')
        self.assertEqual(self.fake.calls, [])

    # -- brand ------------------------------------------------------------

    BRAND = {
        'entityType': 'PRIVATE_PROFIT', 'displayName': 'Acme', 'companyName': 'Acme Inc.',
        'ein': '111111111', 'phone': '+13125550100', 'street': '1 Main', 'city': 'Chicago',
        'state': 'IL', 'postalCode': '60601', 'country': 'US', 'email': 'ops@acme.example',
        'website': 'https://acme.example', 'vertical': 'RETAIL', 'stockSymbol': '',
    }

    def test_brand_submit_creates_the_brand_and_waits_for_vetting(self):
        self.fake.reply(200, {'brandId': 'B1A2B3C', 'status': 'ACTIVE',
                              'identityStatus': 'SELF_DECLARED'})
        result = self._execute('brand_submit', dict(self.BRAND))
        self.assertTrue(result['ok'])
        self.assertEqual((result['state'], result['final']), ('submitted', False))
        self.assertEqual(result['carrier_ref'], 'B1A2B3C')
        self.assertEqual(result['carrier_status'], 'SELF_DECLARED')
        call = self.fake.calls[0]
        self.assertEqual((call['method'], call['url']),
                         ('POST', 'https://api.voicetel.com/v2/csp/brand/nonBlocking'))
        self.assertEqual(call['json']['displayName'], 'Acme')
        self.assertEqual(call['json']['brandRelationship'], 'BASIC_ACCOUNT')
        self.assertNotIn('stockSymbol', call['json'])

    def test_brand_submit_needs_the_required_fields(self):
        result = self._execute('brand_submit', {'displayName': 'Acme'})
        self.assertEqual(result['error_code'], 'missing_fields')
        self.assertEqual(self.fake.calls, [])

    def test_brand_status_maps_every_identity_status(self):
        cases = {
            'VERIFIED': ('verified', True), 'VETTED_VERIFIED': ('vetted_verified', True),
            'UNVERIFIED': ('unverified', True), 'SELF_DECLARED': ('submitted', False),
        }
        for identity, (state, final) in cases.items():
            self.fake.reply(200, {'brandId': 'B1A2B3C', 'status': 'ACTIVE', 'identityStatus': identity})
            result = self._run('status', self.env.company.id, 'brand_submit', 'B1A2B3C')
            self.assertTrue(result['ok'], identity)
            self.assertEqual((result['state'], result['final']), (state, final), identity)
            self.assertEqual(result['carrier_status'], identity)
        self.fake.reply(200, {'brandId': 'B1A2B3C', 'status': 'DELETED', 'identityStatus': 'VERIFIED'})
        self.assertEqual(self._run('status', self.env.company.id, 'brand_submit', 'B1A2B3C')['state'],
                         'deleted')
        self.assertEqual(self.fake.calls[0]['url'], 'https://api.voicetel.com/v2/csp/brand/B1A2B3C')
        self.assertEqual(len(self.fake.calls), 5)

    def test_brand_register_posts_the_registry_brand(self):
        self.fake.reply(201, {'result': {'statusCode': '200', 'status': 'OK'}})
        result = self._execute('brand_register', {'brand_id': 'B1A2B3C', 'name': 'Acme'})
        self.assertTrue(result['ok'])
        call = self.fake.calls[0]
        self.assertEqual(call['url'], 'https://api.voicetel.com/v2.2/messaging/brands')
        self.assertEqual(call['json'], {'messagingBrandName': 'Acme', 'messagingBrandId': 'B1A2B3C'})

    # -- campaign ---------------------------------------------------------

    CAMPAIGN = {
        'brandId': 'B1A2B3C', 'usecase': 'LOW_VOLUME', 'resellerId': 'R000000',
        'description': 'D' * 50, 'messageFlow': 'F' * 50, 'sample1': 'S' * 30,
        'subscriberOptin': True, 'subscriberHelp': False, 'helpMessage': '', 'optinMessage': 'Hi',
    }

    def test_the_campaign_fee_is_quoted_from_the_carrier(self):
        self.fake.reply(200, {
            'usecase': 'LOW_VOLUME', 'monthlyFee': 1.5, 'quarterlyFee': 0, 'annualFee': 0,
            'minSubUsecases': 0, 'maxSubUsecases': 0,
            'mnoMetadata': {'a': {'mno': 'AT&T', 'qualify': True}, 'b': {'mno': 'T-Mobile', 'qualify': False}}})
        result = self._run('quote', self.env.company.id, 'campaign_submit', dict(self.CAMPAIGN))
        self.assertTrue(result['ok'])
        self.assertEqual((result['price'], result['currency'], result['price_stated_by']),
                         (1.5, 'USD', 'carrier'))
        self.assertEqual(result['data']['not_qualified'], ['T-Mobile'])
        self.assertIn('per month', result['detail'])
        call = self.fake.calls[0]
        self.assertEqual((call['method'], call['url']), (
            'GET', 'https://api.voicetel.com/v2/csp/campaignBuilder/brand/B1A2B3C/usecase/LOW_VOLUME'))

    def test_campaign_submit_returns_the_campaign_id_in_review(self):
        self.fake.reply(200, {'campaignId': 'C123456', 'mnoMetadata': {}})
        result = self._execute('campaign_submit', dict(self.CAMPAIGN))
        self.assertTrue(result['ok'])
        self.assertEqual((result['state'], result['final'], result['carrier_ref']),
                         ('in_review', False, 'C123456'))
        body = self.fake.calls[0]['json']
        self.assertEqual(self.fake.calls[0]['url'], 'https://api.voicetel.com/v2/csp/campaignBuilder')
        self.assertIs(body['subscriberHelp'], False)
        self.assertNotIn('helpMessage', body)

    def test_campaign_submit_without_a_reseller_makes_no_call(self):
        payload = dict(self.CAMPAIGN, resellerId='')
        self.assertEqual(self._execute('campaign_submit', payload)['error_code'], 'missing_fields')
        self.assertEqual(self.fake.calls, [])

    def test_campaign_register_posts_the_external_campaign(self):
        self.fake.reply(201, {'result': {'statusCode': '200', 'status': 'OK'}})
        result = self._execute('campaign_register', {
            'campaign_id': 'C123456', 'brand_id': 'B1A2B3C', 'description': 'text'})
        self.assertTrue(result['ok'])
        self.assertEqual((result['state'], result['final']), ('in_review', False))
        self.assertEqual(self.fake.calls[0]['json'], {
            'externalCampaignId': 'C123456', 'campaignDescription': 'text',
            'messagingBrandId': 'B1A2B3C'})

    def test_campaign_status_maps_every_carrier_status(self):
        cases = [
            ('CAMPAIGN_DCA_COMPLETE', [], 'approved', True),
            ('CAMPAIGN_DCA_COMPLETE_NO_NUMBERS_ASSIGNED', [], 'approved', True),
            ('PENDING_DCA', [], 'in_review', False),
            ('DCA_REJECTED', [], 'rejected', True),
            ('CAMPAIGN_EXPIRED', [], 'expired', True),
            ('CAMPAIGN_DCA_COMPLETE', [{'carrier': 'AT&T', 'status': 'ACTIVE'},
                                       {'carrier': 'T-Mobile', 'status': 'SUSPENDED', 'detail': 'spam'}],
             'suspended', False),
            ('CAMPAIGN_DCA_COMPLETE', [{'carrier': 'Verizon', 'status': 'TERMINATED'}],
             'suspended', False),
            ('CAMPAIGN_DCA_COMPLETE', [{'carrier': 'AT&T', 'status': 'UNSUSPENDED'}], 'approved', True),
        ]
        for raw, carriers, state, final in cases:
            self.fake.reply(200, success([{
                'id': 'C123456', 'status': raw, 'numbers': [], 'network': 'B',
                'dca': {'carriers': carriers}}]))
            result = self._run('status', self.env.company.id, 'campaign_submit', 'C123456')
            self.assertTrue(result['ok'], raw)
            self.assertEqual((result['state'], result['final']), (state, final), (raw, carriers))
            self.assertEqual(result['carrier_status'], raw)
        self.assertIn('T-Mobile (SUSPENDED)', self._suspended_detail())
        self.assertEqual(self.fake.calls[0]['params'], {'ids': 'C123456'})
        self.assertEqual(self.fake.calls[0]['url'], 'https://api.voicetel.com/v2.2/messaging/campaigns')

    def _suspended_detail(self):
        self.fake.reply(200, success([{
            'id': 'C123456', 'status': 'CAMPAIGN_DCA_COMPLETE',
            'dca': {'carriers': [{'carrier': 'T-Mobile', 'status': 'SUSPENDED'}]}}]))
        return self._run('status', self.env.company.id, 'campaign_submit', 'C123456')['detail']

    def test_an_unknown_campaign_id_and_a_missing_row_are_not_ok(self):
        self.fake.reply(200, success([{'id': 'C123456', 'status': 'INVALID_ID'}]))
        result = self._run('status', self.env.company.id, 'campaign_submit', 'C123456')
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_code'], 'INVALID_ID')
        self.fake.reply(200, success([]))
        self.assertEqual(self._run('status', self.env.company.id, 'campaign_submit', 'C123456')['error_code'],
                         'not_returned')
        self.fake.reply(200, success([{'id': 'C123456', 'status': 'SOMETHING_NEW'}]))
        self.assertEqual(self._run('status', self.env.company.id, 'campaign_submit', 'C123456')['error_code'],
                         'unknown_status')

    def test_status_many_asks_for_at_most_a_hundred_ids_per_get(self):
        refs = ['C{:04d}'.format(n) for n in range(150)]
        self.fake.reply(200, success([{'id': ref, 'status': 'PENDING_DCA'} for ref in refs[:100]]))
        self.fake.reply(200, success([{'id': ref, 'status': 'CAMPAIGN_DCA_COMPLETE'} for ref in refs[100:]]))
        results = self._run('status_many', self.env.company.id, 'campaign_submit', refs + ['bad id'])
        self.assertEqual(len(self.fake.calls), 2)
        self.assertEqual(len(self.fake.calls[0]['params']['ids'].split(',')), 100)
        self.assertEqual(len(self.fake.calls[1]['params']['ids'].split(',')), 50)
        self.assertEqual(results['C0000']['state'], 'in_review')
        self.assertEqual(results['C0149']['state'], 'approved')
        self.assertEqual(results['bad id']['error_code'], 'invalid_reference')
        self.assertEqual(len(results), 151)

    # -- attach and detach ------------------------------------------------

    def test_attach_200_enabled_and_already_mean_done(self):
        for state in ('enabled', 'already'):
            self.fake.reply(200, success({
                'number': '3125550101', 'campaignId': 'C123456', 'status': state, 'network': 'B',
                'upstreamCnpId': 'CAMP003', 'orderId': '9', 'warning': None}))
            result = self._execute('attach', {'e164': '+13125550101', 'campaign_id': 'C123456'})
            self.assertTrue(result['ok'], state)
            self.assertEqual((result['state'], result['final']), ('done', True), state)
            self.assertEqual(result['carrier_status'], state)
        call = self.fake.calls[0]
        self.assertEqual((call['method'], call['url']), (
            'PUT', 'https://api.voicetel.com/v2.2/numbers/3125550101/messaging-campaign'))
        self.assertEqual(call['json'], {'campaignId': 'C123456'})
        self.assertEqual(call['headers']['Idempotency-Key'], REQUEST_KEY[:64])

    def test_attach_202_is_waiting(self):
        self.fake.reply(202, success({'number': '3125550101', 'campaignId': 'C123456', 'status': 'pending'}))
        result = self._execute('attach', {'e164': '+13125550101', 'campaign_id': 'C123456'})
        self.assertTrue(result['ok'])
        self.assertEqual((result['state'], result['final']), ('waiting', False))

    def test_attach_409_is_not_ok(self):
        self.fake.reply(409, error(409, 'Campaign is not ACTIVE'))
        result = self._execute('attach', {'e164': '+13125550101', 'campaign_id': 'C123456'})
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_code'], '409')
        self.assertFalse(result['retryable'])

    def test_attach_status_follows_the_number(self):
        self.fake.reply(200, success({'enabled': True, 'pending': {'campaignId': 'C123456', 'state': 'routing'}}))
        result = self._run('status', self.env.company.id, 'attach', '+13125550101')
        self.assertEqual((result['state'], result['final']), ('waiting', False))
        self.fake.reply(200, success({'enabled': True, 'campaign': {'id': 'C123456', 'status': 'ACTIVE'}}))
        result = self._run('status', self.env.company.id, 'attach', '+13125550101')
        self.assertEqual((result['state'], result['final']), ('done', True))
        self.assertEqual(self.fake.calls[0]['url'],
                         'https://api.voicetel.com/v2.2/numbers/3125550101/messaging')

    def test_detach_deletes_with_the_campaign_in_the_query(self):
        self.fake.reply(200, success({'campaignId': 'C123456', 'number': '3125550101', 'unassigned': True}))
        result = self._execute('detach', {'e164': '+13125550101', 'campaign_id': 'C123456'})
        self.assertTrue(result['ok'])
        call = self.fake.calls[0]
        self.assertEqual((call['method'], call['params']), ('DELETE', {'campaignId': 'C123456'}))

    # -- land and assign --------------------------------------------------

    def _fake_listing(self, *phone_numbers):
        """A VoiceML client whose number list holds PHONE_NUMBERS; any write is a failure."""
        listed = [SimpleNamespace(phone_number=number, sid='PNpb' + number[-4:], friendly_name=number)
                  for number in phone_numbers]
        client = MagicMock()
        client.incoming_phone_numbers.iter.side_effect = lambda: iter(listed)
        client.incoming_phone_numbers.update.side_effect = AssertionError('land wrote to the carrier')
        self.client = client
        return patch.object(self.env.registry['connect.settings'], 'get_voicetel_client',
                            lambda model: client)

    def test_land_matches_ten_digits_to_the_plus_one_row(self):
        with self._fake_listing('+13125550177', '+13125550999'):
            result = self.adapter.land(self.env.company.id, '+13125550177')
        self.client.incoming_phone_numbers.update.assert_not_called()
        self.assertFalse(self.env['connect.voicetel.number'].search([('phone_number', '=', '+13125550999')]))
        row = self.env['connect.voicetel.number'].search([('phone_number', '=', '+13125550177')])
        self.assertTrue(result['ok'])
        self.assertEqual(result['data'], {'res_model': 'connect.voicetel.number', 'res_id': row.id})

    def test_land_finds_a_row_the_carrier_formats_differently(self):
        with self._fake_listing('(312) 555-0178'):
            result = self.adapter.land(self.env.company.id, '+13125550178')
        self.assertTrue(result['ok'])

    def test_land_reports_a_number_the_account_does_not_list(self):
        with self._fake_listing():
            result = self.adapter.land(self.env.company.id, '+13125550179')
        self.assertFalse(result['ok'])
        self.assertEqual((result['error_code'], result['final']), ('not_listed', False))

    def test_land_reads_the_list_once_and_never_pushes_routes_with_auto_sync_on(self):
        self.settings.set_param('voicetel_auto_sync', True)
        self.addCleanup(self.settings.set_param, 'voicetel_auto_sync', False)
        with self._fake_listing('+13125550176'):
            result = self.adapter.land(self.env.company.id, '+13125550176')
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.client.incoming_phone_numbers.iter.call_count, 1)
        self.client.incoming_phone_numbers.update.assert_not_called()

    def test_land_finds_a_row_that_is_already_in_odoo_without_a_call(self):
        number = self.env['connect.voicetel.number'].create(
            {'phone_number': '+13125550175', 'sid': 'PNpb0175'})
        with self._fake_listing('+13125550175'):
            result = self.adapter.land(self.env.company.id, '+13125550175')
        self.assertEqual(result['data']['res_id'], number.id)
        self.client.incoming_phone_numbers.iter.assert_not_called()

    def _number(self, phone_number):
        return self.env['connect.voicetel.number'].create(
            {'phone_number': phone_number, 'sid': 'PN' + phone_number[-6:]})

    def test_assign_a_direct_line(self):
        connect_user = self._create_connect_user('pb_direct')
        number = self._number('+13125550180')
        result = self.adapter.assign(
            self.env.company.id, '+13125550180', 'direct', connect_user.user.id, False, False)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['data'], {'res_model': number._name, 'res_id': number.id})
        self.assertEqual((number.destination, number.user), ('user', connect_user))
        undone = self.adapter.unassign(self.env.company.id, '+13125550180')
        self.assertTrue(undone['ok'])
        self.assertFalse(number.destination)
        self.assertFalse(number.user)

    def test_assign_an_extension_takes_the_first_free_one_from_100(self):
        connect_user = self._create_connect_user('pb_extension')
        self._number('+13125550181')
        taken = {int(n) for n in self.env['connect.voicetel.exten'].search([]).mapped('number')
                 if n and n.isdigit()}
        expected = next(n for n in range(100, 10000) if n not in taken)
        result = self.adapter.assign(
            self.env.company.id, '+13125550181', 'extension', connect_user.user.id, False, False)
        self.assertTrue(result['ok'], result)
        exten = self.env['connect.voicetel.exten'].browse(result['data']['res_id'])
        self.assertEqual(exten.number, str(expected))
        self.assertEqual(connect_user.voicetel_exten, exten)
        again = self.adapter.assign(
            self.env.company.id, '+13125550181', 'extension', connect_user.user.id, False, False)
        self.assertEqual(again['data']['res_id'], exten.id)

    def test_the_first_free_extension_skips_one_another_provider_holds(self):
        connect_user = self._create_connect_user('pb_other_provider')
        other = self._create_connect_user('pb_other_holder')
        self._number('+13125550173')
        taken = {int(n) for n in self.env['connect.voicetel.exten'].search([]).mapped('number')
                 if n and n.isdigit()}
        first_free = next(n for n in range(100, 10000) if n not in taken)
        # summary_prompt stands in for another provider's extension number field.
        other.sudo().write({'summary_prompt': str(first_free)})
        pbx_fields = lambda model: ['voicetel_exten_number', 'summary_prompt']  # noqa: E731
        with patch.object(self.env.registry['connect.user'], '_pbx_number_fields', pbx_fields):
            result = self.adapter.assign(
                self.env.company.id, '+13125550173', 'extension', connect_user.user.id, False, False)
        self.assertTrue(result['ok'], result)
        exten = self.env['connect.voicetel.exten'].browse(result['data']['res_id'])
        self.assertEqual(exten.number, str(next(n for n in range(100, 10000) if n not in taken | {first_free})))

    def test_assign_a_named_extension_that_is_taken_is_a_plain_error(self):
        first = self._create_connect_user('pb_ext_a')
        second = self._create_connect_user('pb_ext_b')
        self._number('+13125550182')
        self.assertTrue(self.adapter.assign(
            self.env.company.id, '+13125550182', 'extension', first.user.id, False, '7301')['ok'])
        result = self.adapter.assign(
            self.env.company.id, '+13125550182', 'extension', second.user.id, False, '7301')
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_code'], 'assign_failed')
        self.assertIn('7301', result['detail'])
        self.assertFalse(second.voicetel_exten)

    def test_assign_without_a_connect_user_is_a_plain_error(self):
        plain = new_test_user(self.env, login='pb_plain_user')
        self._number('+13125550183')
        for kind in ('direct', 'extension'):
            result = self.adapter.assign(
                self.env.company.id, '+13125550183', kind, plain.id, False, False)
            self.assertFalse(result['ok'])
            self.assertEqual(result['detail'], 'Add this person to Connect first.')

    def test_assign_an_unlanded_number_is_a_plain_error(self):
        connect_user = self._create_connect_user('pb_unlanded')
        result = self.adapter.assign(
            self.env.company.id, '+13125550184', 'direct', connect_user.user.id, False, False)
        self.assertEqual(result['error_code'], 'number_unknown')

    def test_assign_an_agent_needs_the_voice_agent_module(self):
        self._number('+13125550185')
        contains = Environment.__contains__
        with patch.object(Environment, '__contains__',
                          lambda env, name: name != 'connect.agent.provisioning' and contains(env, name)):
            result = self.adapter.assign(self.env.company.id, '+13125550185', 'direct', False, True,
                                         False, agent_id=5)
        self.assertEqual((result['ok'], result['detail']), (False, 'Install the voice agent module'))
        self.assertFalse(self.env['connect.voicetel.number'].search(
            [('phone_number', '=', '+13125550185')]).destination)

    def test_assign_an_agent_without_an_agent_id_never_takes_the_user_id(self):
        connect_user = self._create_connect_user('pb_agent_none')
        self._number('+13125550174')
        result = self.adapter.assign(
            self.env.company.id, '+13125550174', 'direct', connect_user.user.id, True, False)
        self.assertEqual((result['ok'], result['detail']), (False, 'Choose the voice agent'))
        self.assertFalse(self.env['connect.voicetel.number'].search(
            [('phone_number', '=', '+13125550174')]).destination)

    def test_assign_an_agent_sets_the_destination_after_the_agent_line_holds_it(self):
        number = self._number('+13125550186')
        calls = []

        class FakeAgentLines:
            def assign_agent_line(self, company_id, e164, agent_id):
                calls.append(('assign', company_id, e164, agent_id))
                return {'ok': True, 'state': 'done', 'detail': 'held', 'data': {}}

            def release_agent_line(self, company_id, e164):
                calls.append(('release', company_id, e164))
                return {'ok': True, 'state': 'done', 'detail': 'freed', 'data': {}}

        fake_lines = FakeAgentLines()
        contains, getitem = Environment.__contains__, Environment.__getitem__
        with patch.object(Environment, '__contains__',
                          lambda env, name: name == 'connect.agent.provisioning' or contains(env, name)), \
                patch.object(Environment, '__getitem__',
                             lambda env, name: fake_lines if name == 'connect.agent.provisioning'
                             else getitem(env, name)):
            result = self.adapter.assign(
                self.env.company.id, '+13125550186', 'direct', False, True, False, agent_id=5)
            self.assertTrue(result['ok'], result)
            self.assertEqual(number.destination, 'agent')
            self.assertTrue(self.adapter.unassign(self.env.company.id, '+13125550186')['ok'])
        self.assertEqual(calls, [('assign', self.env.company.id, '+13125550186', 5),
                                 ('release', self.env.company.id, '+13125550186')])
        self.assertFalse(number.destination)

    # -- the host guard ---------------------------------------------------

    def test_the_host_setting_refuses_a_host_outside_voicetel(self):
        with self.assertRaises(ValidationError):
            self.settings.set_param('voicetel_numbers_host', 'evil.example.com')

    def test_a_host_outside_voicetel_in_the_parameter_never_receives_the_key(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.voicetel_numbers_host', 'evil.example.com')
        self.fake.reply(200, success({'numbers': []}))
        with self.assertLogs(SETTINGS_LOGGER, level='WARNING'):
            self._run('search', self.env.company.id, '312')
        self.assertEqual(self.fake.calls[0]['url'], 'https://api.voicetel.com/v2.2/inventory')

    def test_a_voicetel_subdomain_is_accepted(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.voicetel_numbers_host', 'sandbox.api.voicetel.com')
        self.fake.reply(200, success({'numbers': []}))
        self._run('search', self.env.company.id, '312')
        self.assertEqual(self.fake.calls[0]['url'], 'https://sandbox.api.voicetel.com/v2.2/inventory')

    # -- the settings screen ----------------------------------------------

    def test_the_settings_screen_saves_the_key_and_forgets_the_typed_value(self):
        self.icp.set_param(REST_PARAMETER, False)
        screen = self.env['res.config.settings'].create({
            'connect_voicetel_rest_api_key_input': 'typed-rest-key'})
        screen.set_values()
        self.assertEqual(self.settings.get_param('voicetel_rest_api_key'), 'typed-rest-key')
        self.assertFalse(screen.connect_voicetel_rest_api_key_input)
        self.assertEqual(screen.connect_voicetel_rest_key_status, 'Saved.')
        self.assertTrue(screen.connect_voicetel_rest_key_saved)
        self.assertEqual(self.icp.get_param(REST_PARAMETER), 'typed-rest-key')

    def test_the_numbers_and_messaging_key_has_no_column(self):
        self.assertFalse(self.settings._fields['voicetel_rest_api_key'].store)
        self.env.cr.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name = 'connect_settings' "
            "AND column_name = 'voicetel_rest_api_key'")
        self.assertFalse(self.env.cr.fetchone())

    def test_the_settings_screen_removes_the_key(self):
        screen = self.env['res.config.settings'].create({})
        self.assertTrue(screen.connect_voicetel_rest_key_saved)
        screen.action_connect_voicetel_remove_rest_key()
        self.assertFalse(self.icp.search_count([('key', '=', REST_PARAMETER)]))
        self.assertFalse(self.settings.get_param('voicetel_rest_api_key'))
        self.assertEqual(
            self.env['res.config.settings'].create({}).connect_voicetel_rest_key_status, 'Not saved.')

    def test_changing_the_numbers_and_messaging_key_does_not_restart_voice_setup(self):
        admin = new_test_user(self.env, login='vt_rest_deck_admin',
                              groups='base.group_user,base.group_system,connect.group_user')
        deck = self.env['connect.voicetel.onboarding'].with_user(admin).create({})
        before = deck._fingerprint()
        self.icp.set_param(REST_PARAMETER, 'another-rest-key')
        self.assertEqual(deck._fingerprint(), before)

    def test_the_settings_screen_refuses_a_host_outside_voicetel(self):
        screen = self.env['res.config.settings'].create({
            'connect_voicetel_numbers_host': 'evil.example.com'})
        with mute_logger('odoo.sql_db'), self.assertRaises(ValidationError):
            screen.set_values()
