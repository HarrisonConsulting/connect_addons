# -*- coding: utf-8 -*-
"""connect_pbx hands every constraint on a moved column to this bridge, and
its pre-migration fails when one is left behind."""

import importlib.util
from pathlib import Path

from odoo.modules.module import get_module_path
from odoo.tests import TransactionCase, tagged
from odoo.tools import SQL


def _pre_migration():
    path = Path(get_module_path('connect_pbx')) / 'migrations' / '19.0.2.1.0' / 'pre-migration.py'
    spec = importlib.util.spec_from_file_location('connect_pbx_pre_19_0_2_1_0', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged('post_install', '-at_install')
class TestPbxHandoverConstraints(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.pre = _pre_migration()
        Module = cls.env['ir.module.module']
        cls.pbx = Module.search([('name', '=', 'connect_pbx')]).id
        cls.bridge = Module.search([('name', '=', 'connect_pbx_twilio')]).id

    def _foreign_key(self, table, column):
        self.env.cr.execute(
            """
            SELECT con.conname
              FROM pg_constraint con
              JOIN pg_class t ON t.oid = con.conrelid
                             AND t.relnamespace = current_schema::regnamespace
              JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = con.conkey[1]
             WHERE con.contype = 'f' AND t.relname = %s AND a.attname = %s
            """,
            (table, column),
        )
        row = self.env.cr.fetchone()
        self.assertTrue(row, 'no foreign key on %s.%s' % (table, column))
        return row[0]

    def _left_with_pbx(self, name, model):
        """Give `name` the single constraint row connect_pbx held before the
        hand-over."""
        cr = self.env.cr
        cr.execute("DELETE FROM ir_model_constraint WHERE name = %s", (name,))
        cr.execute(
            """
            INSERT INTO ir_model_constraint
                (name, module, model, type, create_uid, write_uid, create_date, write_date)
            VALUES (%s, %s, (SELECT id FROM ir_model WHERE model = %s), 'f', 1, 1,
                    now() at time zone 'UTC', now() at time zone 'UTC')
            """,
            (name, self.pbx, model),
        )

    def test_an_installed_database_leaves_connect_pbx_none(self):
        self.assertEqual(self.pre.constraints_left(self.env.cr, self.pbx), [])

    def test_a_key_left_on_a_moved_column_is_found(self):
        for table, column, model in (
            ('connect_user', 'callerid_number', 'connect.user'),
            ('connect_twilio_callflow', 'prompt_audio_id', 'connect.twilio.callflow'),
            ('connect_audio_connect_twilio_twiml_rel', 'connect_audio_id', 'connect.twilio.twiml'),
        ):
            with self.subTest(table=table, column=column):
                name = self._foreign_key(table, column)
                self._left_with_pbx(name, model)
                self.assertIn(name, self.pre.constraints_left(self.env.cr, self.pbx))

    def test_the_caller_id_key_is_handed_over(self):
        name = 'connect_user_callerid_number_fkey'
        actual = self._foreign_key('connect_user', 'callerid_number')
        if actual != name:
            # A database older than the table's name keeps the key under its first name.
            self.env.cr.execute(SQL('ALTER TABLE connect_user RENAME CONSTRAINT %s TO %s',
                                    SQL.identifier(actual), SQL.identifier(name)))
        self.assertIn(name, self.pre.MOVED_CONSTRAINTS)
        self._left_with_pbx(name, 'connect.user')
        self.assertGreaterEqual(
            self.pre.hand_over_constraints(self.env.cr, self.pbx, self.bridge), 1)
        self.assertEqual(self.pre.constraints_left(self.env.cr, self.pbx), [])
        self.env.cr.execute(
            "SELECT module FROM ir_model_constraint WHERE name = %s", (name,))
        self.assertEqual(self.env.cr.fetchall(), [(self.bridge,)])
