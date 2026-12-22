"""The 19.0.3.0.0 and 19.0.3.4.0 upgrades, each run on rows seeded the way the version before left them.

The test cursor already holds the new schema, so the old columns, tables and records are added
inside the test's transaction and rolled back with it.
"""
from importlib import util
import logging

from odoo.exceptions import UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import file_path
from odoo.tools.sql import column_exists, table_exists

from ..models.number import _SYNC
from ..tools.parameters import parameter_key
from ..tools.policy import digest
from .fixtures import SEAT, browser_seat, build_line, live_carrier, record_call, sip_phone

MIGRATION = 'connect_apidaze/migrations/19.0.3.0.0/post-retire-test-calls.py'
OLD_CRONS = ('cron_close_bench_calls', 'cron_health_check')


def load():
    spec = util.spec_from_file_location('apidaze_migration_3_0_0', file_path(MIGRATION))
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged('post_install', '-at_install')
class TestRetireTestCalls(TransactionCase):
    def setUp(self):
        super().setUp()
        live_carrier(self)
        self.user = new_test_user(self.env, login='migration_agent', groups='base.group_user,connect.group_user')
        self.config, self.seat = build_line(self.env, self.user)
        self.cr = self.env.cr
        self.cr.execute('ALTER TABLE connect_apidaze_intent ADD COLUMN IF NOT EXISTS qualification boolean')
        self.cr.execute('ALTER TABLE connect_apidaze_intent ADD COLUMN IF NOT EXISTS endpoint_type varchar')
        self.cr.execute('CREATE TABLE IF NOT EXISTS connect_apidaze_control '
                        '(id serial PRIMARY KEY, intent_id integer REFERENCES connect_apidaze_intent(id))')
        self.cr.execute('CREATE TABLE IF NOT EXISTS connect_apidaze_secret (name varchar PRIMARY KEY, value text)')
        self.cr.execute("INSERT INTO connect_apidaze_secret VALUES ('evidence_key', 'x')")
        # A number phone, as 19.0.2.2.0 held one, with a test call on it and a control on that call.
        self.number = sip_phone(self.env, self.config, self.user, identity='+12025555074@sip.invalid')
        self.env.flush_all()
        self.cr.execute("UPDATE connect_apidaze_endpoint SET endpoint_type = 'number' WHERE id = %s", [self.number.id])
        self.env.invalidate_all()
        self.test_call = record_call(self.env, self.number)
        self.ordinary = record_call(self.env, self.seat)
        self.env.flush_all()
        self.cr.execute("UPDATE connect_apidaze_intent SET qualification = TRUE, endpoint_type = 'number' WHERE id = %s",
                        [self.test_call.id])
        self.cr.execute("UPDATE connect_apidaze_intent SET qualification = FALSE, endpoint_type = 'sipaccount' "
                        "WHERE id = %s", [self.ordinary.id])
        self.cr.execute('INSERT INTO connect_apidaze_control (intent_id) VALUES (%s)', [self.test_call.id])
        self.crons = []
        self.actions = []
        for name in OLD_CRONS:
            cron = self.env['ir.cron'].create({
                'name': name, 'model_id': self.env['ir.model']._get_id('connect.apidaze.intent'),
                'state': 'code', 'code': 'pass', 'interval_number': 1, 'interval_type': 'days'})
            self.env['ir.model.data'].create({'module': 'connect_apidaze', 'name': name, 'model': 'ir.cron', 'res_id': cron.id})
            self.env['ir.model.data'].create({
                'module': 'connect_apidaze', 'name': name + '_ir_actions_server', 'model': 'ir.actions.server',
                'res_id': cron.ir_actions_server_id.id})
            self.actions.append(cron.ir_actions_server_id.id)
            self.crons.append(cron.id)
        self.env.invalidate_all()

    def run_migration(self):
        self.env.flush_all()
        load().migrate(self.cr, '19.0.2.2.0')
        self.env.invalidate_all()

    def state(self):
        self.env.flush_all()
        self.cr.execute('SELECT id, endpoint_type, approved FROM connect_apidaze_endpoint ORDER BY id')
        endpoints = self.cr.fetchall()
        self.cr.execute('SELECT id FROM connect_apidaze_intent ORDER BY id')
        intents = self.cr.fetchall()
        self.cr.execute("SELECT name FROM ir_model_data WHERE module = 'connect_apidaze' AND name = ANY(%s)",
                        [list(OLD_CRONS) + [name + '_ir_actions_server' for name in OLD_CRONS]])
        return endpoints, intents, self.cr.fetchall(), table_exists(self.cr, 'connect_apidaze_secret')

    def test_the_test_calls_the_number_phones_and_the_retired_pieces_go(self):
        self.run_migration()
        endpoints, intents, crons, secret = self.state()
        self.assertNotIn(self.number.id, [row[0] for row in endpoints])
        self.assertEqual([row[0] for row in intents], [self.ordinary.id])
        self.assertEqual(crons, [])
        self.assertFalse(secret)
        self.assertFalse(self.env['ir.cron'].browse(self.crons).exists())
        self.assertFalse(self.env['ir.actions.server'].browse(self.actions).exists())
        self.assertFalse(table_exists(self.cr, 'connect_apidaze_control'))

    def test_the_ordinary_call_and_its_sip_phone_are_left_alone(self):
        before = self.seat.approved
        self.run_migration()
        self.assertTrue(self.seat.exists() and self.ordinary.exists())
        self.assertEqual(self.seat.approved, before)
        self.assertTrue(before)

    def test_call_history_stays_with_the_link_to_a_test_call_cleared(self):
        call = self.env['connect.call'].create({'apidaze_intent_id': self.test_call.id, 'caller_user': self.user.id})
        self.run_migration()
        self.assertTrue(call.exists())
        self.assertFalse(call.apidaze_intent_id)

    def test_a_browser_seat_is_approved_again_only_on_purpose(self):
        self.seat.write({'approved': False})
        seat = browser_seat(self.config, self.user)
        self.assertTrue(seat.approved)
        self.run_migration()
        self.assertFalse(seat.approved)
        self.assertTrue(seat.exists())

    def test_a_message_left_on_a_number_or_a_callflow_step_is_switched_off(self):
        flow = self.env['connect.apidaze.callflow'].create({'name': 'Flow', 'config_id': self.config.id})
        step = self.env['connect.apidaze.callflow.step'].create({'callflow_id': flow.id, 'kind': 'voicemail'})
        number = self.env['connect.apidaze.number'].with_context(connect_apidaze_number_sync=_SYNC).create({
            'config_id': self.config.id, 'e164': '+12025550177', 'voicemail': True})
        self.run_migration()
        self.assertFalse(number.voicemail)
        self.assertFalse(step.exists())
        self.assertTrue(flow.exists())

    def test_it_runs_twice_and_the_second_run_changes_nothing(self):
        self.run_migration()
        first = self.state()
        self.run_migration()
        self.assertEqual(self.state(), first)

    def test_a_fresh_install_has_nothing_to_retire_and_a_new_database_is_left_alone(self):
        load().migrate(self.cr, False)
        self.assertEqual(self.test_call.exists(), self.test_call)
        self.assertEqual(SEAT, self.seat.identity)

    def test_an_old_column_that_is_already_gone_is_not_an_error(self):
        self.run_migration()
        self.cr.execute('ALTER TABLE connect_apidaze_intent DROP COLUMN qualification')
        self.cr.execute('ALTER TABLE connect_apidaze_intent DROP COLUMN endpoint_type')
        self.assertFalse(column_exists(self.cr, 'connect_apidaze_intent', 'qualification'))
        self.run_migration()
        self.assertEqual([row[0] for row in self.state()[1]], [self.ordinary.id])


RETIRE = 'connect_apidaze/migrations/19.0.3.4.0/post-migration.py'
KEY = 'synthetic-retired-key'
SECRET = 'synthetic-retired-secret'
OLD_SECRET = 'connect.apidaze.%s.api_secret' % ('e' * 64)


def load_retire():
    spec = util.spec_from_file_location('apidaze_migration_3_4_0', file_path(RETIRE))
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


@tagged('post_install', '-at_install')
class TestRetireCredentialCopies(TransactionCase):
    """The 19.0.3.4.0 upgrade, on the column and the older secret row as 19.0.3.3.0 left them.

    The test cursor already holds the new schema, so the retired column is added inside the test's
    transaction and rolled back with it. Every key and secret is invented.
    """

    def setUp(self):
        super().setUp()
        self.cr = self.env.cr
        self.parameters = self.env['ir.config_parameter'].sudo()
        self.parameters.set_param('database.is_neutralized', False)
        self.config = self.plan('Retired copies')
        self.key_name = parameter_key(self.config.customer_identity, 'api_key')
        self.secret_name = parameter_key(self.config.customer_identity, 'secret')
        self.env.flush_all()
        self.cr.execute('ALTER TABLE connect_apidaze_config ADD COLUMN IF NOT EXISTS api_key varchar')
        self.cr.execute("SELECT 1 FROM pg_constraint WHERE conname = 'connect_apidaze_config_application_unique'")
        if not self.cr.fetchone():
            self.cr.execute('ALTER TABLE connect_apidaze_config ADD CONSTRAINT connect_apidaze_config_application_unique '
                            'UNIQUE (api_key)')

    def plan(self, name):
        tool = self.env['connect.tool'].create({'name': name, 'adapter': 'apidaze', 'company_id': self.env.company.id})
        return self.env['connect.apidaze.config'].create({'name': name, 'tool_id': tool.id,
                                                          'company_id': self.env.company.id})

    def plant(self, key=KEY, secret=SECRET):
        """The retired copies: the column on this plan, and one older secret row unless SECRET is None."""
        self.env.flush_all()
        self.cr.execute('UPDATE connect_apidaze_config SET api_key = %s WHERE id = %s', [key, self.config.id])
        if secret is not None:
            self.cr.execute('INSERT INTO ir_config_parameter (key, value) VALUES (%s, %s)', [OLD_SECRET, secret])
        self.env.registry.clear_cache('stable')

    def save(self, key=KEY, secret=SECRET):
        """What Settings stores: the two custody rows and the key's hash."""
        self.config._store_credentials(api_key=key, secret=secret)
        self.env.flush_all()

    def run_migration(self):
        self.env.flush_all()
        load_retire().migrate(self.cr, '19.0.3.3.0')
        self.env.invalidate_all()
        self.env.registry.clear_cache('stable')

    def raw(self, key):
        self.cr.execute('SELECT value FROM ir_config_parameter WHERE key = %s', [key])
        row = self.cr.fetchone()
        return row and row[0]

    def assert_retired(self):
        self.assertFalse(column_exists(self.cr, 'connect_apidaze_config', 'api_key'))
        self.cr.execute("SELECT 1 FROM pg_constraint WHERE conname = 'connect_apidaze_config_application_unique'")
        self.assertFalse(self.cr.fetchone())
        self.assertIsNone(self.raw(OLD_SECRET))

    def test_copies_of_saved_credentials_are_dropped_and_the_saved_ones_stay(self):
        self.save()
        self.plant()
        self.run_migration()
        self.assert_retired()
        self.assertEqual((self.raw(self.key_name), self.raw(self.secret_name)), (KEY, SECRET))
        self.assertEqual(self.config.application_hash, digest(KEY))
        self.assertEqual(self.config._credentials(), (KEY, SECRET))

    def test_a_column_the_oldest_schema_made_not_null_is_emptied_and_dropped(self):
        self.save()
        self.plant()
        self.cr.execute("UPDATE connect_apidaze_config SET api_key = 'synthetic-filler-' || id WHERE api_key IS NULL")
        self.cr.execute('ALTER TABLE connect_apidaze_config ALTER COLUMN api_key SET NOT NULL')
        self.run_migration()
        self.assert_retired()
        self.assertEqual(self.config._credentials(), (KEY, SECRET))

    def test_a_saved_credential_wins_over_a_copy_that_differs(self):
        self.save()
        self.plant(key='synthetic-older-key', secret=SECRET)
        self.run_migration()
        self.assert_retired()
        self.assertEqual(self.config._credentials(), (KEY, SECRET))
        self.assertEqual(self.config.application_hash, digest(KEY))

    def test_the_only_copy_is_stored_the_way_settings_stores_it_before_it_is_dropped(self):
        self.plant()
        self.assertEqual(self.config._credentials_set(), set())
        # Several plans may share this database, so the secret row's plan is named here.
        _count, held = load_retire()._retire_secrets(self.env, self.config, False)
        self.assertEqual(held, self.config)
        self.run_migration()
        self.assert_retired()
        self.assertEqual((self.raw(self.key_name), self.raw(self.secret_name)), (KEY, SECRET))
        self.assertEqual(self.config.application_hash, digest(KEY))
        self.assertEqual(self.config._credentials(), (KEY, SECRET))

    def test_a_secret_no_single_plan_holds_stops_the_update_and_is_kept(self):
        other = self.plan('Another plan')
        other._store_credentials(api_key='synthetic-other-key', secret='synthetic-other-secret')
        self.plant()
        with self.assertRaisesRegex(UserError, 'ending eeee'):
            load_retire()._retire_secrets(self.env, self.config | other, False)
        self.assertEqual(self.raw(OLD_SECRET), SECRET)

    def test_a_secret_another_plan_holds_is_dropped_however_many_plans_there_are(self):
        other = self.plan('Another plan')
        other._store_credentials(api_key='synthetic-other-key', secret=SECRET)
        self.plant()
        count, held = load_retire()._retire_secrets(self.env, self.config | other, False)
        self.assertEqual((count, held), (1, self.env['connect.apidaze.config']))
        self.assertIsNone(self.raw(OLD_SECRET))
        self.assertEqual(self.config._credentials_set(), set())

    def test_a_copy_whose_value_cannot_be_used_stops_the_update(self):
        self.plant(key='vault://retired', secret=None)
        with self.assertRaises(ValidationError):
            self.run_migration()

    def test_a_neutralized_copy_stores_nothing_and_drops_the_placeholders(self):
        self.plant(key='neutralized-%s' % self.config.id, secret='')
        self.parameters.set_param('database.is_neutralized', True)
        self.run_migration()
        self.assert_retired()
        self.assertEqual(self.config._credentials_set(), set())
        self.assertFalse(self.config.application_hash)

    def test_it_runs_twice_and_a_new_database_is_left_alone(self):
        self.save()
        self.plant()
        self.run_migration()
        self.run_migration()
        self.assert_retired()
        self.assertEqual(self.config._credentials(), (KEY, SECRET))
        before = self.parameters.search_count([])
        load_retire().migrate(self.cr, None)
        self.assertEqual(self.parameters.search_count([]), before)

    def test_no_value_reaches_the_logs(self):
        self.plant()
        capture = Capture()
        root = logging.getLogger()
        root.addHandler(capture)
        self.addCleanup(root.removeHandler, capture)
        database = logging.getLogger('odoo.sql_db')
        self.addCleanup(database.setLevel, database.level)
        database.setLevel(logging.DEBUG)
        load_retire()._retire_secrets(self.env, self.config, False)
        self.run_migration()
        self.assertTrue(capture.lines, 'nothing was logged, so this proved nothing')
        text = '\n'.join(capture.lines)
        self.assertNotIn(KEY, text)
        self.assertNotIn(SECRET, text)
        self.assertEqual(self.config._credentials(), (KEY, SECRET))
