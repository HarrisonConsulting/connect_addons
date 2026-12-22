"""Both screens in a real browser, from the Settings block, on the fake phone service. No call is placed."""
from odoo.tests import HttpCase, new_test_user, tagged

from ..tools.parameters import parameter_key
from ..tools.policy import digest
from .fake_carrier import SMS_URL, FakeCarrier
from .fixtures import live_database

SETTINGS = '/odoo/action-base_setup.action_general_configuration'


@tagged('post_install', '-at_install')
class TestOnboardingTour(HttpCase):
    def setUp(self):
        super().setUp()
        # A copy of a real database already has a plan in its main company, and the deck opens on that one.
        # The people here belong to a company of their own, so each deck starts from nothing.
        self.company = self.env['res.company'].create({'name': 'Tour company'})
        self.admin = new_test_user(self.env, login='apidaze_deck_admin', company_id=self.company.id,
                                   company_ids=[(6, 0, self.company.ids)],
                                   groups='base.group_user,base.group_system,connect.group_user')
        live_database(self)
        self.env['ir.config_parameter'].sudo().set_param('connect.api_url', 'https://odoo.invalid')

    def deck(self, config):
        return self.env['connect.apidaze.onboarding'].search([('config_id', '=', config.id)])

    def test_company_deck_approves_the_sip_phone_and_turns_calling_on(self):
        Config = self.env['connect.apidaze.config']
        with FakeCarrier() as carrier:
            self.start_tour(SETTINGS, 'apidaze_company_deck', login='apidaze_deck_admin')
        config = Config.search([('name', '=', 'Tour plan')])
        self.assertTrue(config.callback_ready and config.dial_enabled and config.enabled)
        put = carrier.sent('PUT')
        self.assertEqual(len(put), 1)
        self.assertEqual(put[0].body['sms_url'], SMS_URL)
        self.assertEqual(digest(put[0].body['url'].rsplit('/', 1)[-1]), config.callback_hash)
        endpoint = self.env['connect.apidaze.endpoint'].search([('config_id', '=', config.id)])
        self.assertEqual((endpoint.user_id, endpoint.identity, endpoint.caller_id, endpoint.approved),
                         (self.admin, 'tour5073@sip.connect.invalid', '+12025550199', True))
        self.assertFalse(carrier.sent('POST'), 'No call was placed.')
        wizard = self.deck(config)
        self.assertTrue(wizard.finished)
        self.assertFalse(wizard.sip_address)

    def test_person_deck(self):
        tool = self.env['connect.tool'].create({
            'name': 'Tour line', 'adapter': 'apidaze', 'company_id': self.company.id})
        config = self.env['connect.apidaze.config'].create({
            'name': 'AAA Tour line', 'tool_id': tool.id, 'company_id': self.company.id})
        parameters = self.env['ir.config_parameter'].sudo()
        parameters.set_param(parameter_key(config.customer_identity, 'api_key'), 'synthetic-tour-key')
        parameters.set_param(parameter_key(config.customer_identity, 'secret'), 'synthetic-tour-secret')
        # The plan is connected, as it has to be before a person can be added to it.
        config.write({'callback_hash': digest('t' * 43), 'script_readback_hash': digest('t' * 43)})
        person = new_test_user(self.env, login='apidaze_tour_person', name='Tour Person', company_id=self.company.id,
                               company_ids=[(6, 0, self.company.ids)], groups='base.group_user,connect.group_user')
        with FakeCarrier() as carrier:
            config.action_sync_numbers()
            self.start_tour(SETTINGS, 'apidaze_person_deck', login='apidaze_deck_admin')
        self.assertFalse(carrier.sent('PUT'))
        self.assertFalse(carrier.sent('POST'), 'No call was placed.')
        endpoint = self.env['connect.apidaze.endpoint'].search([('user_id', '=', person.id)])
        self.assertEqual(endpoint.identity, 'tour5073@sip.connect.invalid')
        self.assertEqual(endpoint.caller_id, '+12025550199')
        self.assertTrue(endpoint.approved)
        self.assertEqual(person.connect_user.tool_assignment_ids.tool_id, tool)
        self.assertEqual(person.connect_user.originate_provider, 'apidaze')
