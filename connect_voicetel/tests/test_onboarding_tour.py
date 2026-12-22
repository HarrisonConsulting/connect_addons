# -*- coding: utf-8 -*-
"""The Settings block and both decks in a real browser. VoiceTel is a stand-in. No call."""
from unittest.mock import MagicMock, patch

from odoo.tests import HttpCase, new_test_user, tagged

SETTINGS = '/odoo/action-base_setup.action_general_configuration'
KEY = 'connect_voicetel.api_key'


@tagged('post_install', '-at_install')
class TestOnboardingTour(HttpCase):

    def setUp(self):
        super().setUp()
        new_test_user(self.env, login='vt_tour_admin',
                      groups='base.group_user,base.group_system,connect.group_user')
        self.icp = self.env['ir.config_parameter'].sudo()
        self.icp.set_param('connect.api_url', 'https://odoo.invalid')
        self.Settings = self.env['connect.settings'].sudo()
        self.row = self.Settings.search([], limit=1) or self.Settings.create({})
        self.env['connect.tool'].sudo().search([('adapter', '=', 'voicetel')]).write({'active': False})

    def _legacy(self):
        self.row.with_context(skip_protected_fields=True, skip_icp_sync=True).write(
            {'voicetel_api_key': 'old-key', 'voicetel_account_sid': 'ACold'})
        self.icp.set_param('connect.voicetel_api_key', 'old-key')
        self.icp.set_param('connect.voicetel_account_sid', 'ACold')

    def test_settings_block_keeps_the_key_write_only(self):
        self._legacy()
        self.icp.search([('key', '=', KEY)]).unlink()
        self.start_tour(SETTINGS, 'voicetel_settings_block', login='vt_tour_admin')
        self.assertEqual(self.icp.get_param(KEY), 'synthetic-tour-key')
        self.assertEqual(self.Settings.get_param('voicetel_api_key'), 'synthetic-tour-key')
        self.env.cr.execute('SELECT voicetel_api_key FROM connect_settings WHERE id = %s', [self.row.id])
        self.assertEqual(self.env.cr.fetchone()[0], 'old-key')
        self.assertEqual(self.icp.get_param('connect.voicetel_api_key'), 'old-key')
        self.env.cr.execute('SELECT connect_voicetel_api_key_input FROM res_config_settings '
                            'WHERE connect_voicetel_api_key_input IS NOT NULL')
        self.assertFalse(self.env.cr.fetchall())

    def test_company_deck(self):
        self.icp.set_param('connect_voicetel.account_sid', 'ACtour')
        self.icp.set_param(KEY, 'synthetic-tour-key')
        Settings = type(self.env['connect.settings'])
        client = MagicMock()

        def sync(_settings):
            self.env['connect.voicetel.number'].sudo().create({'phone_number': '+13125550102'})
        with patch.object(Settings, 'get_voicetel_client', return_value=client), \
                patch.object(Settings, 'voicetel_sync', sync), \
                patch.object(Settings, 'originate_call') as call:
            self.start_tour(SETTINGS, 'voicetel_company_deck', login='vt_tour_admin')
        call.assert_not_called()
        tool = self.env['connect.tool'].sudo().search([('adapter', '=', 'voicetel')])
        self.assertEqual(tool.name, 'Tour phones')
        deck = self.env['connect.voicetel.onboarding'].sudo().search([], order='id desc', limit=1)
        self.assertTrue(deck.finished)
        self.assertNotIn('synthetic-tour-key', str(deck.evidence))

    def test_person_deck(self):
        self.Settings.set_param('voicetel_phone_enabled', True)
        self.Settings.set_param('voicetel_auto_sync', True)
        tool = self.env['connect.tool'].sudo().create(
            {'name': 'Tour phones', 'adapter': 'voicetel', 'company_id': False})
        Settings = type(self.env['connect.settings'])
        with patch.object(Settings, 'get_voicetel_client', return_value=None):
            domain = self.env['connect.voicetel.domain'].sudo().with_context(no_voicetel_create=True).create({
                'friendly_name': 'AAA tour', 'subdomain': 'vttour', 'sid': 'SD' + '4' * 32, 'cred_list_sid': 'CL' + '4' * 32})
        self.env['connect.voicetel.outgoing_callerid'].sudo().create(
            {'friendly_name': 'Main', 'number': '+13125550103', 'status': 'validated', 'is_default': True})
        person = new_test_user(self.env, login='vt_tour_person', name='Tour Person',
                               groups='base.group_user,connect.group_user')
        with patch.object(type(self.env['connect.user']), '_voicetel_create_sip_account',
                          return_value='CR' + '5' * 32) as create:
            self.start_tour(SETTINGS, 'voicetel_person_deck', login='vt_tour_admin')
        create.assert_called_once()
        user = self.env['connect.user'].sudo().search([('user', '=', person.id)])
        self.assertEqual(user.voicetel_username, 'vttourperson')
        self.assertEqual(user.voicetel_domain, domain)
        self.assertEqual(user.tool_assignment_ids.tool_id, tool)
