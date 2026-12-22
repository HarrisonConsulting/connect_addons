"""Real PostgreSQL checks that upgrades preserve every legacy layout and value."""
import importlib.util
from pathlib import Path
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestMigrationLayouts(TransactionCase):
    def test_legacy_values_and_references_survive_both_upgrade_hooks(self):
        number = self.env['connect.textable.number'].create({
            'name': 'Legacy preservation', 'phone_number': '+12015550128',
            'textable_user_id': 'legacy-synthetic'})
        self.env.flush_all()
        for column in ('account_uid', 'api_key', 'display_account_uid', 'display_api_key',
                       'credential_ref', 'vault_owner_uuid'):
            # Each successive iteration also covers partial layouts.
            self.env.cr.execute('ALTER TABLE connect_textable_number ADD COLUMN IF NOT EXISTS ' + column + ' varchar')
            self.env.cr.execute('UPDATE connect_textable_number SET ' + column + '=%s WHERE id=%s',
                                ['synthetic-preserved-' + column, number.id])
            for version in ('19.0.1.0.3', '19.0.1.0.4'):
                for phase in ('pre', 'post'):
                    spec = importlib.util.spec_from_file_location('preserve',
                        Path(__file__).parents[1] / ('migrations/' + version + '/' + phase + '-migrate.py'))
                    migration = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(migration)
                    migration.migrate(self.env.cr, '19.0.1.0.2')
                self.env.cr.execute('SELECT connect_legacy_' + column + ' FROM connect_textable_number WHERE id=%s', [number.id])
                self.assertEqual(self.env.cr.fetchone()[0], 'synthetic-preserved-' + column)
        self.assertFalse(self.env['ir.config_parameter'].sudo().search([
            ('key', '=', number._credential_parameter_key('api_key'))]))

    def test_fresh_model_has_no_legacy_fields(self):
        for column in ('account_uid', 'api_key', 'display_account_uid', 'display_api_key',
                       'credential_ref', 'vault_owner_uuid'):
            self.assertNotIn(column, self.env['connect.textable.number']._fields)

    def test_conflicting_preservation_columns_refuse_transactionally(self):
        class Rollback(Exception):
            pass
        with self.assertRaises(Rollback):
            with self.env.cr.savepoint():
                self.env.cr.execute('ALTER TABLE connect_textable_number ADD COLUMN account_uid varchar')
                self.env.cr.execute('ALTER TABLE connect_textable_number ADD COLUMN connect_legacy_account_uid varchar')
                spec = importlib.util.spec_from_file_location('preserve_conflict',
                    Path(__file__).parents[1] / 'migrations/19.0.1.0.4/pre-migrate.py')
                migration = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(migration)
                with self.assertRaisesRegex(RuntimeError, 'conflicting legacy columns'):
                    migration.migrate(self.env.cr, '19.0.1.0.3')
                raise Rollback()
        self.env.cr.execute("SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema=current_schema() AND table_name='connect_textable_number'")
        self.assertNotIn('connect_legacy_account_uid', {row[0] for row in self.env.cr.fetchall()})
