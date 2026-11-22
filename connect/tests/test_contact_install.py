# -*- coding: utf-8 -*-
from unittest.mock import patch

from odoo.modules.module import load_script
from odoo.tests import TransactionCase, tagged
from odoo.tools.misc import file_path

from .. import post_init_hook
from ..models import contact_enforcement
from ..tools.contact_contract import ADMISSION_KEY_PARAM, COMMITMENT_KEY_PARAM, STAGES


@tagged('post_install', '-at_install')
class TestContactInstall(TransactionCase):

    def _wipe(self):
        self.env.cr.execute('DELETE FROM connect_contact_enforcement')
        self.env['ir.config_parameter'].sudo().search(
            [('key', 'in', (COMMITMENT_KEY_PARAM, ADMISSION_KEY_PARAM))]).unlink()
        self.env.invalidate_all()
        self.env.registry.clear_cache()

    def _rows(self, company):
        return self.env['connect.contact.enforcement'].sudo().search([('company_id', '=', company.id)])

    def test_post_init_hook_creates_rows_and_keys(self):
        self._wipe()
        with patch.object(type(self.env['oduist.license']), 'update_license_status'), \
                patch('odoo.addons.connect._alias_legacy_xmlids'):
            post_init_hook(self.env)
        rows = self._rows(self.env.company)
        self.assertEqual(sorted(rows.mapped('deny_class')), sorted(STAGES))
        states = {r.deny_class: r.state for r in rows}
        self.assertEqual(states['safety'], 'enforce')
        self.assertEqual(states['fcc_revocation'], 'enforce')
        self.assertEqual({states[c] for c in STAGES if c not in ('safety', 'fcc_revocation')}, {'observe'})
        icp = self.env['ir.config_parameter'].sudo()
        self.assertEqual(len(icp.get_param(COMMITMENT_KEY_PARAM)), 64)
        self.assertEqual(len(icp.get_param(ADMISSION_KEY_PARAM)), 64)
        post_init_hook(self.env)
        self.assertEqual(len(self._rows(self.env.company)), len(STAGES))

    def test_hook_and_migration_share_one_function(self):
        migration = load_script(
            file_path('connect/migrations/19.0.4.7.0/post-migrate.py'), 'connect_contact_post_migrate')
        Gate = type(self.env['connect.contact.gate'])
        with patch.object(Gate, '_ensure_install_state', autospec=True) as ensure, \
                patch.object(type(self.env['oduist.license']), 'update_license_status'), \
                patch('odoo.addons.connect._alias_legacy_xmlids'):
            post_init_hook(self.env)
            migration.migrate(self.env.cr, '19.0.4.6.21')
        self.assertEqual(ensure.call_count, 2)

    def test_missing_row_meaning(self):
        self._wipe()
        contact_enforcement._WARNED.clear()
        Enforcement = self.env['connect.contact.enforcement']
        with self.assertLogs('odoo.addons.connect.models.contact_enforcement', level='WARNING') as logs:
            self.assertEqual(Enforcement._state(self.env.company.id, 'safety'), 'enforce')
            self.assertEqual(Enforcement._state(self.env.company.id, 'fcc_revocation'), 'enforce')
            self.assertEqual(Enforcement._state(self.env.company.id, 'coverage'), 'observe')
            Enforcement._state(self.env.company.id, 'coverage')
        self.assertEqual(len(logs.records), 3)

    def test_new_company_gets_rows(self):
        company = self.env['res.company'].create({'name': 'Contact gate company'})
        self.assertEqual(len(self._rows(company)), len(STAGES))

    def test_install_state_failure_is_not_swallowed(self):
        Gate = type(self.env['connect.contact.gate'])
        with patch.object(Gate, '_ensure_install_state', side_effect=RuntimeError('no keys')), \
                patch.object(type(self.env['oduist.license']), 'update_license_status'), \
                patch('odoo.addons.connect._alias_legacy_xmlids'):
            with self.assertRaises(RuntimeError):
                post_init_hook(self.env)
