"""Plans driven end to end through the installed carrier adapters.

No adapter is faked: each plan runs through the registry model the carrier module serves. Only the
carrier HTTP is faked, and each test asserts every request the fake saw. A carrier class is skipped
when its module is not installed.
"""
import importlib
from datetime import timedelta
from unittest.mock import patch

import requests

from odoo import Command, fields
from odoo.api import Environment
from odoo.tests import tagged

from .common import E164, ProvisioningCase

REST_KEY = 'compose-rest-key-0123456789'
ACCOUNT_SID = 'AC' + '7' * 32
SDK_KEY = 'compose-sdk-key'
TEN = E164[2:]
BRAND_ID = 'BVT0001'
CAMPAIGN_ID = 'CVT0001'
TEXT_E164 = '+13125550142'
APIDAZE_OTHER = '+12025550199'
APIDAZE_BOUGHT = '+13125550177'
APIDAZE_ORDER = {'state': 'IL', 'starts_with': '1312'}
REGISTERED = {'result': {'statusCode': '200', 'status': 'OK'}}


def success(data):
    return {'status': 'success', 'data': data}


class FakeVoiceML:
    """Stands in for the httpx request the VoiceML SDK sends for the number list, and records it."""

    def __init__(self, httpx):
        self.httpx = httpx
        self.listed = []
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get('params')))
        if method != 'GET' or not url.endswith('/IncomingPhoneNumbers.json'):
            raise AssertionError('Unexpected VoiceML request: %s %s' % (method, url))
        body = {'incoming_phone_numbers': [
            {'sid': 'PN' + number[-4:], 'phone_number': number, 'friendly_name': number} for number in self.listed]}
        return self.httpx.Response(200, json=body, request=self.httpx.Request(method, url))


class CarrierCase(ProvisioningCase):
    """A plan on one installed carrier, with the Vault test double holding its keys."""

    carrier_module = None

    def setUp(self):
        super().setUp()
        if not self._installed(self.carrier_module):
            self.skipTest('%s is not installed.' % self.carrier_module)
        self.params = self.env['ir.config_parameter'].sudo()
        if 'vault.adapter' in self.env.registry:
            fake = importlib.import_module('odoo.addons.vault.tests.fake_adapter').FakeVaultAdapter()
            self.startPatcher(patch.object(type(self.params), '_get_adapter_safe', return_value=fake))
        self.params.set_param('database.is_neutralized', False)

    def _installed(self, module):
        return bool(module) and bool(self.env['ir.module.module'].sudo().search_count(
            [('name', '=', module), ('state', '=', 'installed')]))

    def _number_wizard(self, **values):
        return self.env['connect.provisioning.number.wizard'].with_user(self.user).create(
            dict({'assignee_user_id': self.user.id, 'price_estimate': 2.0}, **values))

    def _poll(self, request):
        request.sudo().next_poll_at = fields.Datetime.now() - timedelta(hours=1)
        self.Request._cron_poll()


@tagged('post_install', '-at_install')
class TestVoiceTelPlans(CarrierCase):
    carrier_module = 'connect_voicetel'

    def setUp(self):
        super().setUp()
        httpx = importlib.import_module('httpx')
        rest = importlib.import_module('odoo.addons.connect_voicetel.tests.test_rest_client')
        self.adapter_module = importlib.import_module('odoo.addons.connect_voicetel.models.provisioning')
        self.rest = rest.FakeVoiceTel()
        self.startPatcher(self.rest.patch())
        self.addCleanup(self.rest.assert_drained, self)
        self.sdk = FakeVoiceML(httpx)
        self.startPatcher(patch.object(httpx.Client, 'request', self.sdk))
        settings = self.env['connect.settings'].sudo()
        settings.set_param('voicetel_auto_sync', False)
        self.params.set_param('connect_voicetel.rest_api_key', REST_KEY)
        self.params.set_param('connect.voicetel_account_sid', ACCOUNT_SID)
        self.params.set_param('connect.voicetel_api_key', SDK_KEY)
        self.rest_base = 'https://%s' % settings._voicetel_numbers_host()
        self.listing_url = 'https://%s/2010-04-01/Accounts/%s/IncomingPhoneNumbers.json' % (
            settings._voicetel_api_host(), ACCOUNT_SID)
        self.connect_user = self.env['connect.user'].with_context(
            no_clear_cache=True, no_voicetel_create=True).create({'user': self.user.id, 'voicetel_sip_enabled': False})

    def sent(self):
        """Every REST request as (method, path, params, body, idempotency key); each carries the bearer key."""
        for call in self.rest.calls:
            self.assertEqual(call['headers']['Authorization'], 'Bearer ' + REST_KEY)
        return [(call['method'], call['url'][len(self.rest_base):], call.get('params'), call.get('json'),
                 call['headers'].get('Idempotency-Key')) for call in self.rest.calls]

    def test_a_picked_number_is_searched_ordered_landed_and_given_a_direct_line(self):
        self.rest.reply(200, success({'numbers': [
            {'number': TEN, 'city': 'Chicago', 'province': 'IL', 'rateCenter': 'CHCGO'}]}))
        wizard = self._number_wizard(carrier='voicetel')
        wizard.action_next()
        wizard.action_search()
        self.assertEqual(wizard.line_ids.mapped('e164'), [E164])
        wizard.line_ids.action_pick()
        wizard.action_next()
        root = wizard.root_id
        assign = root.step_ids
        self.assertEqual((root.action, assign.action), ('order', 'assign'))
        self.confirm(root)
        self.rest.reply(201, success({'orderId': 9001, 'amountCharged': '1.25',
                                      'numbersOrdered': [{'number': TEN}], 'failed': []}))
        self.sdk.listed = ['+19995550100', E164]
        self.run_submit()

        self.assertEqual(self.sent(), [
            ('GET', '/v2.2/inventory', {'tnMask': '312', 'quantity': 10}, None, None),
            ('POST', '/v2.2/orders', None, {'numbers': [{'number': TEN, 'route': 6}]}, root.request_key[:64]),
        ])
        self.assertEqual(self.sdk.calls, [('GET', self.listing_url, {})])
        self.assertEqual((root.state, root.carrier_ref, root.price_charged), ('done', '9001', 1.25))
        self.assertEqual((assign.state, assign.e164), ('done', E164))
        row = self.env['connect.voicetel.number'].sudo().search([('phone_number', '=', E164)])
        self.assertEqual(len(row), 1)
        self.assertEqual((row.destination, row.user), ('user', self.connect_user))

    def test_a_registration_runs_through_the_registry_to_approved_and_attaches(self):
        with self.pages(self.site_pages()), self.terms_page():
            wizard = self.env['connect.provisioning.registration.wizard'].with_user(self.user).create({})
            wizard.write({'vertical': 'PROFESSIONAL', 'attest_legal_name': True, 'attest_actual_sender': True,
                          'registration_route': 'voicetel_csp', 'attest_csp_of_record': True,
                          'price_estimate': 5.0})
            wizard.brand_id.sudo().registry_state = 'draft'
            for _step in range(4):
                wizard.action_next()
            brand, campaign, root = wizard.brand_id, wizard.campaign_id, wizard.root_id
            brand_submit, brand_register, campaign_submit, campaign_register = root._plan()
            self.assertEqual(root._plan().mapped('action'),
                             ['brand_submit', 'brand_register', 'campaign_submit', 'campaign_register'])
            self.confirm(root)

            self.rest.reply(200, {'brandId': BRAND_ID, 'identityStatus': 'SELF_DECLARED'})
            self.run_submit()
            self.assertEqual((brand_submit.state, brand.registry_brand_id), ('waiting', BRAND_ID))
            self.rest.reply(200, {'brandId': BRAND_ID, 'identityStatus': 'VERIFIED', 'status': 'ACTIVE'})
            self._poll(brand_submit)
            self.assertEqual((brand_submit.state, brand.registry_state), ('done', 'verified'))

            self.rest.reply(200, REGISTERED).reply(200, {'campaignId': CAMPAIGN_ID})
            self.run_submit()
            self.assertEqual(brand_register.state, 'done')
            self.assertEqual((campaign_submit.state, campaign.registry_campaign_id), ('waiting', CAMPAIGN_ID))
            approved = success([{'id': CAMPAIGN_ID, 'status': 'CAMPAIGN_DCA_COMPLETE', 'dca': {'carriers': []}}])
            self.rest.reply(200, approved)
            self._poll(campaign_submit)
            self.assertEqual((campaign_submit.state, campaign.registry_state), ('done', 'approved'))

            self.rest.reply(200, REGISTERED)
            self.run_submit()
            self.assertEqual(campaign_register.state, 'waiting')
            self.assertEqual(campaign.registry_state, 'approved')
            self.rest.reply(200, approved)
            self._poll(campaign_register)
            self.assertEqual((campaign_register.state, campaign.registry_state), ('done', 'approved'))

            self.env['connect.voicetel.number'].sudo().with_context(skip_voicetel_sync=True).create(
                {'phone_number': E164, 'sid': 'PN0199', 'friendly_name': E164})
            attach = self.make_request(action='attach', e164=E164, campaign_id=campaign.id, brand_id=brand.id)
            self.confirm(attach)
            self.rest.reply(200, success({'status': 'enabled', 'orderId': 77, 'network': 'tmo'}))
            self.run_submit()
            self.assertEqual(attach.state, 'done')
            self.assertEqual(campaign._attached_e164s(), [E164])

            text_number = None
            if self._installed('connect_textable'):
                text_number = self.env['connect.textable.number'].sudo().create({
                    'name': 'Compose texting line', 'phone_number': TEXT_E164,
                    'textable_user_id': 'tx-compose', 'campaign_state': 'not_approved',
                    'campaign_use_case': 'transactional'})
                text_attach = self.make_request(
                    carrier='textable', action='attach', e164=TEXT_E164, campaign_id=campaign.id,
                    brand_id=brand.id)
                self.confirm(text_attach)
                self.run_submit()
                self.assertEqual(text_attach.state, 'done')

        fields_of = self.adapter_module
        brand_body = {name: value for name, value in brand_submit.payload_resolved.items()
                      if name in fields_of.BRAND_FIELDS and value not in (None, '')}
        brand_body.setdefault('brandRelationship', 'BASIC_ACCOUNT')
        campaign_body = {name: value for name, value in campaign_submit.payload_resolved.items()
                         if name in fields_of.CAMPAIGN_FIELDS and value not in (None, '')}
        self.assertEqual((campaign_body['brandId'], campaign_body['resellerId']), (BRAND_ID, 'R000000'))
        self.assertEqual(self.sent(), [
            ('POST', '/v2/csp/brand/nonBlocking', None, brand_body, brand_submit.request_key[:64]),
            ('GET', '/v2/csp/brand/' + BRAND_ID, None, None, None),
            ('POST', '/v2.2/messaging/brands', None,
             {'messagingBrandName': brand.brand_name, 'messagingBrandId': BRAND_ID}, brand_register.request_key[:64]),
            ('POST', '/v2/csp/campaignBuilder', None, campaign_body, campaign_submit.request_key[:64]),
            ('GET', '/v2.2/messaging/campaigns', {'ids': CAMPAIGN_ID}, None, None),
            ('POST', '/v2.2/messaging/campaigns', None,
             {'externalCampaignId': CAMPAIGN_ID, 'campaignDescription': campaign.description or '',
              'messagingBrandId': BRAND_ID}, campaign_register.request_key[:64]),
            ('GET', '/v2.2/messaging/campaigns', {'ids': CAMPAIGN_ID}, None, None),
            ('PUT', '/v2.2/numbers/%s/messaging-campaign' % TEN, None, {'campaignId': CAMPAIGN_ID},
             attach.request_key[:64]),
        ])
        self.assertEqual(self.sdk.calls, [])
        if text_number is not None:
            self.assertEqual(campaign._attached_e164s('textable'), [TEXT_E164])
            self.assertEqual((text_number.campaign_state, text_number.campaign_reference),
                             ('approved', CAMPAIGN_ID))
            self.assertTrue(text_number.campaign_projected)
            policy = self.env['connect.sms.policy'].sudo()._number_policy(text_number)
            self.assertEqual(policy.help_reply, campaign.help_message.strip())
            self.assertEqual(policy.stop_confirmation, campaign.optout_message.strip())
            self.assertEqual(policy.projected_campaign_reference, CAMPAIGN_ID)


@tagged('post_install', '-at_install')
class TestApidazePlans(CarrierCase):
    carrier_module = 'connect_apidaze'

    def setUp(self):
        super().setUp()
        fixtures = importlib.import_module('odoo.addons.connect_apidaze.tests.fixtures')
        fake_carrier = importlib.import_module('odoo.addons.connect_apidaze.tests.fake_carrier')
        fixtures.arm(self)
        if 'oduist.license' in self.env:
            self.startPatcher(patch.object(type(self.env['oduist.license']), 'check_license', return_value=True))
        self.user.sudo().write({'group_ids': [Command.link(self.env.ref('connect.group_user').id)]})
        self.config, _endpoint = fixtures.build_line(self.env, self.user)
        self.config.write({'own_application': True})
        self.carrier = fake_carrier.FakeCarrier(numbers=[{'number': APIDAZE_OTHER[1:]}]).start()
        self.addCleanup(self.carrier.stop)
        self.network = self.startPatcher(
            patch.object(requests.Session, 'send', side_effect=AssertionError('network')))

    def sent(self):
        self.assertEqual({request.api_key for request in self.carrier.requests}, {'synthetic-app'})
        return [(request.method, request.path, request.body) for request in self.carrier.requests]

    def _bought_plan(self, **values):
        wizard = self._number_wizard(carrier='apidaze', **values)
        wizard.action_next()
        wizard.action_next()
        root = wizard.root_id
        self.assertEqual((root.action, root.payload_frozen), ('order', APIDAZE_ORDER))
        self.confirm(root)
        return root, root.step_ids

    def test_a_blind_buy_is_read_bought_landed_and_given_a_direct_line(self):
        root, assign = self._bought_plan()
        self.run_submit()
        self.assertEqual(self.sent(), [
            ('GET', 'numbers', None), ('PUT', 'number', APIDAZE_ORDER), ('GET', 'numbers', None)])
        self.assertEqual(self.network.call_count, 0)
        self.assertEqual((root.state, root.result, root.e164), ('done', {'before': [APIDAZE_OTHER]}, APIDAZE_BOUGHT))
        self.assertEqual((assign.state, assign.e164), ('done', APIDAZE_BOUGHT))
        row = self.env['connect.apidaze.number'].sudo().search(
            [('config_id', '=', self.config.id), ('e164', '=', APIDAZE_BOUGHT)])
        self.assertTrue(row.listed)
        self.assertIn(self.user, row.user_ids)

    def test_an_agent_line_says_to_install_the_voice_agent_module(self):
        if not self._installed('modelnexus_ai_core'):
            self.skipTest('modelnexus_ai_core is not installed, so no AI agent can be chosen.')
        agent = self.env['mnx.agent'].create({'name': 'Compose front desk'})
        root, assign = self._bought_plan(assignee_kind='agent', assignee_user_id=False,
                                  assignee_agent_ref='mnx.agent,%d' % agent.id)
        self.assertEqual(assign.payload_frozen['agent_id'], agent.id)
        contains = Environment.__contains__
        with patch.object(Environment, '__contains__',
                          lambda env, name: name != 'connect.agent.provisioning' and contains(env, name)):
            self.run_submit()
        self.assertEqual(self.sent(), [
            ('GET', 'numbers', None), ('PUT', 'number', APIDAZE_ORDER), ('GET', 'numbers', None)])
        self.assertEqual(root.state, 'done')
        self.assertEqual((assign.state, assign.error_code, assign.error_detail),
                         ('failed', 'agent_module_missing', 'Install the voice agent module first.'))
        row = self.env['connect.apidaze.number'].sudo().search(
            [('config_id', '=', self.config.id), ('e164', '=', APIDAZE_BOUGHT)])
        self.assertFalse(row.destination)
