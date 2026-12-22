# -*- coding: utf-8 -*-
"""An upgrade keeps scanning off; a new install scans."""
import importlib.util
from pathlib import Path

from odoo.tests import TransactionCase, tagged

KEY = 'connect.card_guard_scan_all'


def _migration():
    path = Path(__file__).parents[1] / 'migrations' / '19.0.4.11.0' / 'post-migrate.py'
    spec = importlib.util.spec_from_file_location('connect_card_guard_migration', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged('post_install', '-at_install')
class TestCardGuardMigration(TransactionCase):

    def _settings(self):
        settings = self.env['connect.settings'].sudo()
        settings.get_param('card_guard')
        return settings.search([], limit=1)

    def _stored(self):
        self.env.invalidate_all()
        return (self._settings().card_guard_scan_all,
                self.env['ir.config_parameter'].sudo().get_param(KEY))

    def test_a_new_install_scans_every_recording(self):
        defaults = self.env['connect.settings'].sudo().default_get(['card_guard_scan_all'])
        self.assertTrue(defaults['card_guard_scan_all'])

    def test_an_upgrade_turns_scanning_off_in_both_stores(self):
        self._settings().write({'card_guard_scan_all': True})
        self.env['ir.config_parameter'].sudo().search([('key', '=', KEY)]).unlink()
        _migration().migrate(self.env.cr, '19.0.4.10.0')
        self.assertEqual(self._stored(), (False, 'False'))

    def test_a_stored_choice_survives_a_rerun(self):
        self._settings().write({'card_guard_scan_all': True})
        _migration().migrate(self.env.cr, '19.0.4.10.0')
        self.assertEqual(self._stored(), (True, 'True'))
