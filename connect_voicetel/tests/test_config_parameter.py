# -*- coding: utf-8 -*-
"""Where the Account SID and API key are read from, and what Settings says about it."""
from unittest.mock import patch

from lxml import etree

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged

SID = 'connect_voicetel.account_sid'
KEY = 'connect_voicetel.api_key'
INPUT = 'connect_voicetel_api_key_input'


class ParameterCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.admin = new_test_user(cls.env, login='vt_param_admin',
                                  groups='base.group_user,base.group_system')
        cls.plain = new_test_user(cls.env, login='vt_param_plain', groups='base.group_user')
        cls.icp = cls.env['ir.config_parameter'].sudo()
        cls.icp.search([('key', 'in', [SID, KEY, 'connect.voicetel_api_key',
                                       'connect.voicetel_account_sid'])]).unlink()
        cls.Settings = cls.env['connect.settings'].sudo()
        cls.row = cls.Settings.search([], limit=1) or cls.Settings.create({})
        cls.row.with_context(skip_protected_fields=True, skip_icp_sync=True).write(
            {'voicetel_api_key': False, 'voicetel_account_sid': False, 'display_voicetel_api_key': False})

    def _legacy(self, key='old-key', sid='ACold'):
        """An upgraded database: the column and its mirror, as the old form left them."""
        self.row.with_context(skip_protected_fields=True, skip_icp_sync=True).write(
            {'voicetel_api_key': key, 'voicetel_account_sid': sid})
        self.icp.set_param('connect.voicetel_api_key', key)
        self.icp.set_param('connect.voicetel_account_sid', sid)

    def _stored_legacy(self):
        self.env.flush_all()
        self.env.cr.execute('SELECT voicetel_api_key, voicetel_account_sid FROM connect_settings WHERE id = %s',
                            [self.row.id])
        column = self.env.cr.fetchone()
        self.env.cr.execute("SELECT key, value FROM ir_config_parameter WHERE key IN "
                            "('connect.voicetel_api_key', 'connect.voicetel_account_sid') ORDER BY key")
        return column, self.env.cr.fetchall()

    def _screen(self, user=None, **vals):
        return self.env['res.config.settings'].with_user(user or self.admin).create(vals)


@tagged('post_install', '-at_install')
class TestReadOrder(ParameterCase):

    def test_the_parameter_wins_over_the_column_and_mirror(self):
        self._legacy()
        self.icp.set_param(KEY, 'new-key')
        self.icp.set_param(SID, 'ACnew')
        self.assertEqual(self.Settings.get_param('voicetel_api_key'), 'new-key')
        self.assertEqual(self.Settings.get_param('voicetel_account_sid'), 'ACnew')

    def test_with_no_parameter_the_old_value_still_works(self):
        self._legacy()
        self.assertEqual(self.Settings.get_param('voicetel_api_key'), 'old-key')
        self.assertEqual(self.Settings.get_param('voicetel_account_sid'), 'ACold')

    def test_a_blank_parameter_is_not_a_value(self):
        self._legacy()
        self.env.cr.execute("INSERT INTO ir_config_parameter (key, value) VALUES (%s, '')", [KEY])
        self.env.registry.clear_cache()
        self.assertEqual(self.Settings.get_param('voicetel_api_key'), 'old-key')
        self.assertEqual(self.Settings._voicetel_credential_source('voicetel_api_key'), 'legacy')

    def test_the_client_uses_what_get_param_resolves(self):
        """Vault overrides get_param, and a key it owns may have no row here at all."""
        IrConfig = type(self.icp)
        original = IrConfig.get_param

        def resolving(model, key, default=False):
            return 'held-elsewhere' if key == KEY else original(model, key, default)
        self.icp.set_param(SID, 'ACnew')
        with patch.object(IrConfig, 'get_param', resolving), \
                patch('odoo.addons.connect_voicetel.models.settings.Client') as client:
            self.Settings.get_voicetel_client()
        self.assertEqual(client.call_args.kwargs['api_key'], 'held-elsewhere')
        self.assertEqual(client.call_args.kwargs['account_sid'], 'ACnew')

    def test_someone_outside_the_group_never_gets_the_key(self):
        self.icp.set_param(KEY, 'new-key')
        IrConfig = type(self.icp)
        original = IrConfig.get_param
        asked = []

        def watching(model, key, default=False):
            asked.append(key)
            return original(model, key, default)
        with patch.object(IrConfig, 'get_param', watching):
            found = self.env['connect.settings'].with_user(self.plain).get_param('voicetel_api_key')
        self.assertFalse(found)
        self.assertNotIn(KEY, asked)

    def test_every_reader_gets_the_parameter(self):
        self.icp.set_param(KEY, 'new-key')
        self.icp.set_param(SID, 'ACnew')
        self.Settings.set_param('rest_provider', 'voicetel')
        self.assertEqual(self.Settings._get_client_credentials(), ('ACnew', 'new-key'))


@tagged('post_install', '-at_install')
class TestStatusWords(ParameterCase):

    def test_nothing_saved(self):
        screen = self._screen()
        self.assertEqual(screen.connect_voicetel_key_status, 'Not saved.')
        self.assertEqual(screen.connect_voicetel_sid_status, 'Not saved.')
        self.assertFalse(screen.connect_voicetel_key_saved)

    def test_an_upgraded_database_says_the_old_value_is_in_use(self):
        self._legacy()
        screen = self._screen()
        self.assertIn('An older value from before this screen is in use', screen.connect_voicetel_key_status)
        self.assertIn('An older value from before this screen is in use', screen.connect_voicetel_sid_status)
        self.assertFalse(screen.connect_voicetel_key_saved)

    def test_a_stale_parameter_cannot_win_silently(self):
        """A database that kept a row from before the old migration: it wins, and the screen says so."""
        self._legacy()
        self.icp.set_param(KEY, 'stale-key')
        self.assertEqual(self.Settings.get_param('voicetel_api_key'), 'stale-key')
        status = self._screen().connect_voicetel_key_status
        self.assertIn('this is the one in use', status)
        self.assertIn('An older value', status)
        self.assertIn('not being used', status)

    def test_looking_never_reads_the_key(self):
        self.icp.set_param(KEY, 'new-key')
        IrConfig = type(self.icp)
        original = IrConfig.get_param
        asked = []

        def watching(model, key, default=False):
            asked.append(key)
            return original(model, key, default)
        with patch.object(IrConfig, 'get_param', watching):
            screen = self._screen()
            values = screen.read([INPUT, 'connect_voicetel_key_status', 'connect_voicetel_key_saved'])[0]
        self.assertNotIn(KEY, asked)
        self.assertFalse(values[INPUT])
        self.assertNotIn('new-key', str(values))


@tagged('post_install', '-at_install')
class TestSavingTheKey(ParameterCase):

    def test_the_input_stores_the_parameter_and_is_blanked(self):
        screen = self._screen(**{INPUT: '  new-key  '})
        screen.set_values()
        self.assertEqual(self.icp.get_param(KEY), 'new-key')
        self.assertFalse(screen.with_user(self.admin)[INPUT])

    def test_an_empty_input_keeps_what_is_saved(self):
        self.icp.set_param(KEY, 'new-key')
        self._screen().set_values()
        self.assertEqual(self.icp.get_param(KEY), 'new-key')

    def test_the_sid_goes_through_its_parameter(self):
        self._screen(connect_voicetel_account_sid='ACnew').set_values()
        self.assertEqual(self.icp.get_param(SID), 'ACnew')
        self.assertEqual(self._screen().connect_voicetel_account_sid, 'ACnew')

    def test_credential_labels_do_not_match_another_settings_field(self):
        fields_ = self.env['res.config.settings']._fields
        expected = {
            'connect_voicetel_account_sid': 'VoiceTel account SID',
            'connect_voicetel_api_key_input': 'VoiceTel API key',
        }
        for name, label in expected.items():
            self.assertEqual(fields_[name].string, label)
            for other, field in fields_.items():
                if other != name:
                    self.assertNotEqual(field.string, label, other)

    def test_no_secret_field_is_a_config_parameter(self):
        field = self.env['res.config.settings']._fields[INPUT]
        self.assertFalse(getattr(field, 'config_parameter', None))
        self.assertEqual(field.groups, 'base.group_system')
        self.assertEqual(self.env['res.config.settings']._fields['connect_voicetel_account_sid'].config_parameter, SID)

    def test_old_rows_are_never_rewritten(self):
        self._legacy()
        before = self._stored_legacy()
        self._screen(**{INPUT: 'new-key'}, connect_voicetel_account_sid='ACnew').set_values()
        self.assertEqual(self._stored_legacy(), before)
        self._screen().with_user(self.admin).action_connect_voicetel_remove_key()
        self.assertEqual(self._stored_legacy(), before)

    def test_an_enforced_binding_refuses_the_save_in_words(self):
        IrConfig = type(self.icp)
        words = "'connect_voicetel.api_key' is owned by Vault; rotate it in Vault, not in Settings."
        original = IrConfig.set_param

        def refusing(model, key, value):
            if key == KEY:
                raise UserError(words)
            return original(model, key, value)
        screen = self._screen(**{INPUT: 'new-key'})
        with patch.object(IrConfig, 'set_param', refusing):
            with self.assertRaises(UserError) as caught:
                screen.set_values()
            self.assertEqual(str(caught.exception), words)
            with self.assertRaises(UserError):
                self._screen().action_connect_voicetel_remove_key()

    def test_a_failed_save_blanks_what_was_typed(self):
        """The real commit and rollback are proven on a disposable database; this proves the wiring."""
        Screen = type(self.env['res.config.settings'])
        screen = self._screen(**{INPUT: 'new-key'})
        with patch.object(Screen, 'set_values', side_effect=UserError('refused')), \
                patch.object(Screen, '_connect_voicetel_scrub_input') as scrub:
            with self.assertRaises(UserError):
                screen.execute()
        scrub.assert_called_once()

    def test_a_retried_failure_keeps_what_was_typed(self):
        from psycopg2 import errors
        Screen = type(self.env['res.config.settings'])
        screen = self._screen(**{INPUT: 'new-key'})
        with patch.object(Screen, 'set_values', side_effect=errors.SerializationFailure()), \
                patch.object(Screen, '_connect_voicetel_scrub_input') as scrub:
            with self.assertRaises(errors.SerializationFailure):
                screen.execute()
        scrub.assert_not_called()


@tagged('post_install', '-at_install')
class TestRemovingTheKey(ParameterCase):

    def test_remove_deletes_the_parameter(self):
        self.icp.set_param(KEY, 'new-key')
        screen = self._screen()
        self.assertTrue(screen.connect_voicetel_key_saved)
        screen.action_connect_voicetel_remove_key()
        self.assertFalse(self.icp.search_count([('key', '=', KEY)]))
        self.assertFalse(self.Settings.get_param('voicetel_api_key'))
        self.assertEqual(self._screen().connect_voicetel_key_status, 'Not saved.')

    def test_after_remove_the_screen_says_an_old_key_is_back_in_use(self):
        self._legacy()
        self.icp.set_param(KEY, 'new-key')
        self._screen().action_connect_voicetel_remove_key()
        self.assertEqual(self.Settings.get_param('voicetel_api_key'), 'old-key')
        self.assertIn('An older value', self._screen().connect_voicetel_key_status)

    def test_only_a_system_administrator_can_remove(self):
        self.icp.set_param(KEY, 'new-key')
        screen = self._screen()
        with self.assertRaises(AccessError):
            screen.with_user(self.plain).sudo().action_connect_voicetel_remove_key()
        self.assertTrue(self.icp.search_count([('key', '=', KEY)]))


@tagged('post_install', '-at_install')
class TestViews(TransactionCase):

    def test_the_singleton_form_lost_only_the_two_fields(self):
        arch = etree.fromstring(self.env.ref('connect_voicetel.connect_settings_form_voicetel').arch_db)
        fields = {node.get('name') for node in arch.iter('field')}
        self.assertFalse(fields & {'voicetel_account_sid', 'display_voicetel_api_key', 'voicetel_api_key'})
        self.assertTrue({'voicetel_api_host', 'voicetel_balance', 'voicetel_sip_suffix', 'voicetel_stun_server',
                         'voicetel_phone_enabled', 'voicetel_fetch_call_prices'} <= fields)
        buttons = {node.get('name') for node in arch.iter('button')}
        self.assertTrue({'voicetel_sync', 'get_voicetel_balance'} <= buttons)
        self.assertTrue(arch.xpath("//page[@name='voicetel_diagnostics']"))

    def test_the_settings_block_never_holds_a_value_field(self):
        arch = etree.fromstring(self.env.ref('connect_voicetel.res_config_settings_view_form_connect_voicetel').arch_db)
        self.assertEqual(arch.xpath("//field[@name='%s']" % INPUT)[0].get('password'), 'True')
        block = arch.xpath("//block[@name='connect_voicetel_account']")[0]
        self.assertEqual(block.get('invisible'), 'not module_connect_voicetel')
