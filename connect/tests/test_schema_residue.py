import importlib.util
import os
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       'migrations', '19.0.4.10.0', 'end-drop-residue.py')


def _load():
    spec = importlib.util.spec_from_file_location('connect_end_drop_residue', _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged('post_install', '-at_install')
class TestSchemaResidue(TransactionCase):
    """The database holds none of the retired tables, and the update script drops only those."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.script = _load()
        cls.residue = [table for table, _most in cls.script.RESIDUE]

    def _present(self, tables):
        self.env.cr.execute("SELECT relname FROM pg_class WHERE relkind = 'r' AND relname = ANY(%s)", [list(tables)])
        return {name for (name,) in self.env.cr.fetchall()}

    def _clear(self):
        owned = self.script._owned_tables(self.env)
        for table in reversed(self.residue):
            if table not in owned:
                self.env.cr.execute('DROP TABLE IF EXISTS "%s" CASCADE' % table)

    def test_no_retired_table_is_left_unowned(self):
        owned = self.script._owned_tables(self.env)
        self.assertEqual(self._present(self.residue) - owned, set())

    def test_the_retired_rule_xmlid_is_gone(self):
        module, name, model = self.script.XMLID
        if model in self.env:
            return
        self.assertFalse(self.env['ir.model.data'].search_count(
            [('module', '=', module), ('name', '=', name)]))

    def test_no_relation_row_names_a_dropped_table(self):
        owned = self.script._owned_tables(self.env)
        names = self.env['ir.model.relation'].search([('name', 'in', self.residue)]).mapped('name')
        self.assertEqual(set(names) - owned, set())

    def test_a_queue_table_under_another_name_is_owned(self):
        if 'connect.work.binding' in self.env:
            self.assertIn(self.env['connect.work.binding']._table, self.script._owned_tables(self.env))

    def test_no_module_is_left_mid_update(self):
        self.assertFalse(self.env['ir.module.module'].search_count(
            [('state', 'in', ('to upgrade', 'to remove', 'to install'))]))

    def test_drops_seed_rows_in_key_order_and_runs_again_as_a_no_op(self):
        self._clear()
        cr = self.env.cr
        cr.execute("""
            CREATE TABLE connect_byoc (id serial PRIMARY KEY);
            CREATE TABLE connect_outgoing_rule (id serial PRIMARY KEY, name varchar, pattern varchar,
                                                byoc integer REFERENCES connect_byoc(id));
            INSERT INTO connect_outgoing_rule (name, pattern) VALUES ('All destinations', '+'), ('All destinations', '+');
            CREATE TABLE connect_query_prompt (id serial PRIMARY KEY, name varchar, content text);
            INSERT INTO connect_query_prompt (name, content) VALUES ('Satisfaction level',
                'Assess the customer''s level of satisfaction based on the transcript context.');
            CREATE TABLE connect_query (id serial PRIMARY KEY, query_prompt integer REFERENCES connect_query_prompt(id));
            CREATE TABLE connect_query_connect_query_source_rel (connect_query_id integer REFERENCES connect_query(id));
        """)
        self.script.migrate(cr, '19.0.4.9.1')
        self.assertEqual(self._present(self.residue), set())
        self.script.migrate(cr, '19.0.4.10.0')
        self.assertEqual(self._present(self.residue), set())

    def _migrate_warns(self):
        with self.assertLogs(level='WARNING') as logs:
            self.script.migrate(self.env.cr, '19.0.4.9.1')
        return '\n'.join(logs.output)

    def test_a_rule_someone_wrote_stays_with_a_warning(self):
        self._clear()
        self.env.cr.execute("""
            CREATE TABLE connect_outgoing_rule (id serial PRIMARY KEY, name varchar, pattern varchar);
            INSERT INTO connect_outgoing_rule (name, pattern) VALUES ('Only Canada', '+1');
        """)
        self.assertIn('connect_outgoing_rule stays', self._migrate_warns())
        self.assertEqual(self._present(['connect_outgoing_rule']), {'connect_outgoing_rule'})

    def test_more_rows_than_the_seed_stay_with_a_warning(self):
        self._clear()
        self.env.cr.execute("CREATE TABLE connect_byoc (id serial PRIMARY KEY); INSERT INTO connect_byoc DEFAULT VALUES;")
        self.assertIn('connect_byoc stays for a person to read: it holds 1 rows', self._migrate_warns())
        self.assertEqual(self._present(['connect_byoc']), {'connect_byoc'})

    def test_a_prompt_someone_edited_stays_and_so_does_nothing_else(self):
        self._clear()
        self.env.cr.execute("""
            CREATE TABLE connect_query_prompt (id serial PRIMARY KEY, name varchar, content text);
            INSERT INTO connect_query_prompt (name, content) VALUES ('Sentiment analysis', 'Our own wording.');
            CREATE TABLE connect_query (id serial PRIMARY KEY, query_prompt integer REFERENCES connect_query_prompt(id));
        """)
        self.assertIn('connect_query_prompt stays', self._migrate_warns())
        self.assertEqual(self._present(['connect_query_prompt', 'connect_query']), {'connect_query_prompt'})

    def test_seed_prompts_are_dropped(self):
        self._clear()
        self.env.cr.execute("""
            CREATE TABLE connect_query_prompt (id serial PRIMARY KEY, name varchar, content text);
            INSERT INTO connect_query_prompt (name, content) VALUES ('Key words',
                'Identify the key words and phrases that are frequently repeated in this conversation.');
        """)
        self.script.migrate(self.env.cr, '19.0.4.9.1')
        self.assertEqual(self._present(['connect_query_prompt']), set())

    def test_a_kept_table_keeps_what_it_points_at(self):
        self._clear()
        self.env.cr.execute("""
            CREATE TABLE connect_query_prompt (id serial PRIMARY KEY, name varchar, content text);
            CREATE TABLE connect_query (id serial PRIMARY KEY, query_prompt integer REFERENCES connect_query_prompt(id));
            INSERT INTO connect_query DEFAULT VALUES;
        """)
        output = self._migrate_warns()
        self.assertIn('connect_query stays', output)
        self.assertIn('connect_query_prompt stays for a person to read: connect_query points at it', output)
        self.assertEqual(self._present(['connect_query_prompt', 'connect_query']),
                         {'connect_query_prompt', 'connect_query'})

    def test_a_table_a_loaded_model_uses_stays(self):
        with patch.object(self.script, 'RESIDUE', (('res_partner', 0),)):
            self.script.migrate(self.env.cr, '19.0.4.9.1')
        self.assertEqual(self._present(['res_partner']), {'res_partner'})
