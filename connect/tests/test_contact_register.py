# -*- coding: utf-8 -*-
from unittest.mock import patch

import psycopg2

from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger


@tagged('post_install', '-at_install')
class TestContactRegister(TransactionCase):

    def setUp(self):
        super().setUp()
        self.Egress = self.env['connect.contact.egress'].sudo()
        self.origin = self.env['connect.contact.origin'].sudo().create({
            'key': 'register_test', 'name': 'Register test', 'module': 'connect'})

    def _row(self, site, kind, module='connect'):
        return self.Egress.create({'module': module, 'site': site, 'kind': kind, 'origin_key': 'register_test'})

    def _gate(self, row, module='connect'):
        return self.env['connect.contact.egress_gate'].sudo().create({
            'egress_id': row.id, 'module': module, 'kind': 'wrapper', 'test_ref': 'connect.tests:T.t'})

    def test_gated_end_to_end_computed_from_register(self):
        send = self._row('register.send', 'wrapper')
        self._row('register.internal', 'internal')
        self.origin.invalidate_recordset()
        self.assertFalse(self.origin.gated_end_to_end)
        gate = self._gate(send)
        self.assertTrue(send.gated)
        self.origin.invalidate_recordset()
        self.assertTrue(self.origin.gated_end_to_end)
        gate.unlink()
        self.assertFalse(send.gated)

    def test_uninstalled_gate_module_clears_gated(self):
        send = self._row('register.send', 'wrapper')
        self._gate(send)
        self.origin.invalidate_recordset()
        self.assertTrue(self.origin.gated_end_to_end)
        installed = self.Egress._installed_modules() - {'connect'}
        with patch.object(type(self.Egress), '_installed_modules', return_value=installed):
            self.origin.invalidate_recordset()
            self.assertFalse(self.origin.gated_end_to_end)
            self.assertNotIn('register_test', self.Egress._gated_client_origins())

    @mute_logger('odoo.sql_db')
    def test_excluded_row_requires_reason(self):
        with self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            self._row('register.excluded', 'excluded')
            self.env.flush_all()

    def test_shipped_gate_rows_name_tests_in_their_module(self):
        for gate in self.env['connect.contact.egress_gate'].sudo().search([]):
            module, _, rest = gate.test_ref.partition('.tests.')
            self.assertEqual(module, gate.module, gate.test_ref)
            self.assertIn(':', rest, gate.test_ref)
            cls_name, _, method = rest.split(':', 1)[1].partition('.')
            self.assertTrue(cls_name.startswith('Test') and method.startswith('test_'), gate.test_ref)
