# -*- coding: utf-8 -*-
"""A setting each company has its own never becomes one value for all of them."""
import importlib.util
import logging
from pathlib import Path

from odoo.modules.module import get_manifest
from odoo.tests import TransactionCase, tagged
from odoo.tools import parse_version

VALUES = {'twilio_wa_locations': True, 'twilio_sms_policy': 'caller'}


@tagged('post_install', '-at_install')
class TestCompanySettings(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.settings = cls.env['connect.settings'].sudo()
        cls.icp = cls.env['ir.config_parameter'].sudo()
        cls.other = cls.env['res.company'].create({'name': 'Second company'})
        cls.keys = ['connect.%s' % name for name in VALUES]

    def _values(self, company):
        return {name: self.settings.with_company(company).get_param(name) for name in VALUES}

    def test_a_company_keeps_its_own_settings(self):
        before = self._values(self.other)
        for name, value in VALUES.items():
            self.settings.set_param(name, value)
        self.assertEqual(self._values(self.env.company), VALUES)
        self.assertEqual(self._values(self.other), before)
        self.assertFalse(self.icp.search([('key', 'in', self.keys)]))

    def test_no_per_company_setting_has_a_system_parameter(self):
        names = self.settings._config_parameter_names()
        self.assertFalse([name for name in names if self.settings._fields[name].company_dependent])
        self.assertIn('account_sid', names)

    def test_the_migration_removes_the_parameter_and_keeps_every_company(self):
        self.settings.with_company(self.other).set_param('twilio_wa_locations', True)
        self.settings.set_param('twilio_wa_locations', False)
        self.icp.set_param('connect.twilio_sms_policy', 'fixed')
        kept = [self._values(company) for company in (self.env.company, self.other)]
        [path] = (Path(__file__).parents[1] / 'migrations').glob('*/post-company-settings.py')
        self.assertLessEqual(parse_version(path.parent.name), parse_version(get_manifest('connect_twilio')['version']),
                             'an upgrade skips a script numbered above the module')
        spec = importlib.util.spec_from_file_location('company_settings_migration', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.env.flush_all()
        with self.assertLogs(module._logger, logging.INFO) as logs:
            module.migrate(self.env.cr, None)
        self.assertIn('connect.twilio_sms_policy', logs.output[0])
        self.env.invalidate_all()
        self.assertFalse(self.icp.search([('key', 'in', self.keys)]))
        self.assertEqual([self._values(company) for company in (self.env.company, self.other)], kept)
