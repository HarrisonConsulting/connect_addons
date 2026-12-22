# -*- coding: utf-8 -*-
from unittest.mock import patch

from lxml import etree

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestApidazeCheckbox(TransactionCase):

    def test_it_is_editable(self):
        view = self.env.ref('connect_enterprise.res_config_settings_view_form_connect_enterprise')
        field = etree.fromstring(view.arch_db).xpath("//field[@name='module_connect_apidaze']")
        self.assertEqual(len(field), 1)
        self.assertFalse(field[0].get('readonly'))

    def test_it_shows_what_is_installed(self):
        module = self.env['ir.module.module'].sudo().search([('name', '=', 'connect_apidaze')])
        screen = self.env['res.config.settings'].create({})
        self.assertEqual(screen.module_connect_apidaze, module.state == 'installed')

    def test_a_tick_installs_the_module(self):
        Screen = type(self.env['res.config.settings'])
        module = self.env['ir.module.module'].sudo().search([('name', '=', 'connect_apidaze')])
        module.write({'state': 'uninstalled'})
        with patch.object(Screen, '_install_modules', return_value=False) as install:
            screen = self.env['res.config.settings'].create({})
            screen.module_connect_apidaze = True
            screen.execute()
        self.assertIn(module, install.call_args.args[0])
