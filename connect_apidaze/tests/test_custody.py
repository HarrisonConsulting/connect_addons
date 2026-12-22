"""Credentials on Settings. Every value is invented; nothing reaches a carrier."""
from datetime import timedelta
import logging
from unittest.mock import patch

from psycopg2 import IntegrityError

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger
from odoo.tools.misc import file_open
from odoo.tools.sql import column_exists

from ..tools.parameters import parameter_key
from ..tools.policy import digest
from .fixtures import SEAT

KEY = 'synthetic-custody-key'
SECRET = 'synthetic-custody-secret'
LEGACY_KEY = 'connect.apidaze.%s.api_secret' % ('d' * 64)
LEGACY_VALUE = 'synthetic-legacy-secret'
LEGACY_API_KEY = 'synthetic-legacy-app'


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@tagged('post_install', '-at_install')
class TestCustody(TransactionCase):
    def setUp(self):
        super().setUp()
        self.admin = new_test_user(self.env, login='apidaze_custody_admin',
                                   groups='base.group_user,base.group_system,connect.group_user')
        self.other = new_test_user(self.env, login='apidaze_custody_other',
                                   groups='base.group_user,base.group_erp_manager,connect.group_user')
        tool = self.env['connect.tool'].create({'name': 'Custody', 'adapter': 'apidaze',
                                               'company_id': self.env.company.id})
        self.config = self.env['connect.apidaze.config'].create({
            'name': 'Custody', 'tool_id': tool.id, 'company_id': self.env.company.id})
        self.parameters = self.env['ir.config_parameter'].sudo()
        self.key_name = parameter_key(self.config.customer_identity, 'api_key')
        self.secret_name = parameter_key(self.config.customer_identity, 'secret')

    def form(self, **values):
        values.setdefault('apidaze_config_id', self.config.id)
        return self.env['res.config.settings'].with_user(self.admin).create(values)

    def save(self, **values):
        form = self.form(**values)
        form.execute()
        form.flush_recordset()
        return form

    def raw(self, name):
        """What the parameter NAME serves, or None when no row is kept. An emptied row serves its empty value."""
        self.env.flush_all()
        self.env.cr.execute('SELECT value FROM ir_config_parameter WHERE key = %s', [name])
        row = self.env.cr.fetchone()
        if not row:
            return None
        return self.parameters.get_param(name) if row[0] else row[0]

    def holders_of(self, value):
        """The tables of this module, and the Settings form, that hold VALUE in any column.

        A row is read as the database keeps it, so a value in any column of any row is found. The
        parameter row is left out: it is the one place a credential lives, under its own key.
        """
        self.env.flush_all()
        self.env.cr.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() "
            "AND table_type = 'BASE TABLE' AND (table_name LIKE %s OR table_name = 'res_config_settings') "
            "ORDER BY table_name", ['connect\\_apidaze\\_%'])
        tables = [name for (name,) in self.env.cr.fetchall()]
        self.assertIn('connect_apidaze_config', tables)
        found = []
        for table in tables:
            self.env.cr.execute('SELECT EXISTS (SELECT 1 FROM "%s" row WHERE strpos(row_to_json(row)::text, %%s) > 0)' % table,
                                [value])
            if self.env.cr.fetchone()[0]:
                found.append(table)
        return found

    def row_text(self, table, record_id):
        self.env.flush_all()
        self.env.cr.execute('SELECT row_to_json(t)::text FROM %s t WHERE id = %%s' % table, [record_id])
        return self.env.cr.fetchone()[0]

    def open_intent(self, state='accepted'):
        user = self.admin
        endpoint = self.env['connect.apidaze.endpoint'].create({
            'config_id': self.config.id, 'user_id': user.id, 'endpoint_type': 'sipaccount',
            'identity': SEAT, 'caller_id': '+12025550101'})
        return self.env['connect.apidaze.intent'].create({
            'key': 'k' * 43, 'endpoint_id': endpoint.id, 'company_id': self.env.company.id,
            'user_id': user.id, 'config_id': self.config.id, 'endpoint': endpoint.identity,
            'caller': endpoint.caller_id,
            'destination': '+12025550102', 'duration_limit': 60, 'nonce_hash': '0' * 64,
            'state': state, 'expires': fields.Datetime.now() + timedelta(seconds=60)})

    def neutralize(self):
        with file_open('connect_apidaze/data/neutralize.sql') as sql:
            self.env.flush_all()
            self.env.cr.execute(sql.read())
        self.env.invalidate_all()
        self.env.registry.clear_cache()

    # Saving
    def test_save_keeps_the_values_only_in_the_parameters(self):
        form = self.save(apidaze_api_key_input=KEY, apidaze_secret_input=SECRET)
        self.assertEqual(self.raw(self.key_name), KEY)
        self.assertEqual(self.raw(self.secret_name), SECRET)
        self.assertEqual(self.holders_of(KEY), [])
        self.assertEqual(self.holders_of(SECRET), [])
        self.assertEqual(self.config._credentials(), (KEY, SECRET))
        self.assertEqual(self.config.application_hash, digest(KEY))
        self.assertNotIn('api_key', self.config._fields)
        self.assertFalse(form.apidaze_api_key_input)
        self.assertFalse(form.apidaze_secret_input)
        for text in (str(form.sudo().read(list(form._fields))),
                     str(self.env['res.config.settings'].with_user(self.admin).get_values()),
                     str(self.env['res.config.settings'].with_user(self.admin).default_get(list(form._fields)))):
            self.assertNotIn(KEY, text)
            self.assertNotIn(SECRET, text)

    def test_the_scan_finds_a_value_in_any_column_of_this_module(self):
        self.open_intent()
        for table, column in (('connect_apidaze_config', 'name'), ('connect_apidaze_endpoint', 'identity'),
                              ('connect_apidaze_intent', 'caller')):
            with self.subTest(table=table):
                self.assertEqual(self.holders_of(KEY), [])
                self.env.cr.execute('UPDATE "%s" SET "%s" = %%s' % (table, column), [KEY])
                self.assertEqual(self.holders_of(KEY), [table])
                self.env.cr.execute('UPDATE "%s" SET "%s" = %%s' % (table, column), ['replaced'])

    def test_no_input_is_a_config_parameter_field(self):
        fields_ = self.env['res.config.settings']._fields
        for name in ('apidaze_api_key_input', 'apidaze_secret_input', 'apidaze_api_key_set',
                     'apidaze_secret_set', 'apidaze_config_id'):
            self.assertFalse(getattr(fields_[name], 'config_parameter', None), name)
            self.assertTrue(fields_[name].help, name)

    def test_flags_say_set_or_not_set_without_reading_the_value(self):
        form = self.form()
        self.assertFalse(form.apidaze_api_key_set or form.apidaze_secret_set)
        self.save(apidaze_secret_input=SECRET)
        form = self.form()
        form.invalidate_recordset()
        with patch.object(type(self.parameters), 'get_param') as read:
            self.assertFalse(form.apidaze_api_key_set)
            self.assertTrue(form.apidaze_secret_set)
            read.assert_not_called()

    def test_blank_leaves_what_is_saved(self):
        self.save(apidaze_api_key_input=KEY, apidaze_secret_input=SECRET)
        self.save()
        self.save(apidaze_api_key_input='', apidaze_secret_input=False)
        self.save(apidaze_api_key_input='   ', apidaze_secret_input='  ')
        self.assertEqual(self.raw(self.key_name), KEY)
        self.assertEqual(self.raw(self.secret_name), SECRET)
        self.assertEqual(self.config.application_hash, digest(KEY))
        self.save(apidaze_secret_input=SECRET + '2')
        self.assertEqual(self.raw(self.key_name), KEY)
        self.assertEqual(self.raw(self.secret_name), SECRET + '2')

    def test_remove_clears(self):
        form = self.save(apidaze_api_key_input=KEY, apidaze_secret_input=SECRET)
        form.action_apidaze_remove_credentials()
        self.assertIsNone(self.raw(self.key_name))
        self.assertIsNone(self.raw(self.secret_name))
        self.assertFalse(self.config.application_hash)
        with self.assertRaises(UserError):
            self.config._credentials()

    def test_a_bad_value_is_refused_without_repeating_it(self):
        for values in ({'apidaze_secret_input': 'vault://x'}, {'apidaze_api_key_input': 'has:colon'},
                       {'apidaze_api_key_input': 'has space'}, {'apidaze_api_key_input': 'k' * 129},
                       {'apidaze_secret_input': 's' * 1025}):
            with self.assertRaises(ValidationError) as caught:
                self.form(**values)
            self.assertNotIn(list(values.values())[0], str(caught.exception))
        self.assertIsNone(self.raw(self.key_name))
        self.assertIsNone(self.raw(self.secret_name))

    def test_no_application_chosen_is_said_in_words(self):
        form = self.env['res.config.settings'].with_user(self.admin).create({'apidaze_config_id': False})
        with self.assertRaisesRegex(UserError, 'Choose the APIdaze application'):
            form.write({'apidaze_secret_input': SECRET})

    def test_the_same_key_cannot_serve_two_applications(self):
        self.save(apidaze_api_key_input=KEY)
        tool = self.env['connect.tool'].create({'name': 'Second', 'adapter': 'apidaze',
                                               'company_id': self.env.company.id})
        second = self.env['connect.apidaze.config'].create({
            'name': 'Second', 'tool_id': tool.id, 'company_id': self.env.company.id})
        with self.assertRaisesRegex(ValidationError, 'already saved on another'):
            self.form(apidaze_config_id=second.id, apidaze_api_key_input=KEY)
        with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError):
            second.write({'application_hash': digest(KEY)})
            second.flush_recordset()

    # Who may
    def test_only_a_system_administrator_can_change_them(self):
        self.save(apidaze_api_key_input=KEY)
        config = self.config.with_user(self.other).sudo()
        with self.assertRaises(AccessError):
            config._store_credentials(secret=SECRET)
        with self.assertRaises(AccessError):
            config._remove_credentials()
        with self.assertRaises(AccessError):
            self.env['res.config.settings'].with_user(self.other).create({
                'apidaze_config_id': self.config.id, 'apidaze_secret_input': SECRET})
        with self.assertRaises(AccessError):
            self.env['res.config.settings'].with_user(self.other).sudo().create({
                'apidaze_config_id': self.config.id, 'apidaze_secret_input': SECRET})
        self.assertEqual(self.raw(self.key_name), KEY)
        self.assertIsNone(self.raw(self.secret_name))

    # Open calls
    def test_changing_is_refused_while_a_call_is_open(self):
        self.save(apidaze_api_key_input=KEY, apidaze_secret_input=SECRET)
        intent = self.open_intent()
        for state in ('unknown', 'accepted', 'dialing', 'cancel_pending'):
            intent.state = state
            for values in ({'apidaze_api_key_input': KEY + '2'}, {'apidaze_secret_input': SECRET + '2'}):
                with self.assertRaisesRegex(ValidationError, 'still open'):
                    self.form(**values)
            with self.assertRaisesRegex(ValidationError, 'still open'):
                self.form().action_apidaze_remove_credentials()
            with self.assertRaisesRegex(ValidationError, 'still open'):
                self.config.write({'application_hash': digest(KEY + '2')})
        self.assertEqual(self.raw(self.key_name), KEY)
        self.assertEqual(self.raw(self.secret_name), SECRET)
        intent.state = 'completed'
        self.save(apidaze_secret_input=SECRET + '2')
        self.assertEqual(self.raw(self.secret_name), SECRET + '2')

    def test_first_entry_is_allowed_with_a_call_left_open(self):
        # An upgraded application has no new credentials, and cleaning up an open
        # call needs them. Refusing here would leave that call stuck.
        self.open_intent()
        self.save(apidaze_api_key_input=KEY)
        self.save(apidaze_secret_input=SECRET)
        self.assertEqual(self.config._credentials(), (KEY, SECRET))

    def test_api_key_alone_no_longer_locks_a_config(self):
        self.open_intent('completed')
        self.save(apidaze_api_key_input=KEY)
        self.save(apidaze_api_key_input=KEY + '2')
        self.assertEqual(self.config.application_hash, digest(KEY + '2'))
        with self.assertRaisesRegex(ValidationError, 'cannot be reassigned'):
            self.config.write({'region': 'EU-WEST'})

    def test_identity_cannot_move_away_from_saved_credentials(self):
        self.save(apidaze_secret_input=SECRET)
        with self.assertRaisesRegex(ValidationError, 'Remove the saved credentials'):
            self.config.write({'customer_identity': '11111111-1111-4111-8111-111111111111'})

    # Legacy
    def test_a_legacy_secret_row_stays_untouched_and_unread(self):
        self.parameters.set_param(LEGACY_KEY, LEGACY_VALUE)
        read_names = []
        get_param = type(self.parameters).get_param

        def recording(model, key, default=False):
            if key.startswith('connect.apidaze.'):
                read_names.append(key)
            return get_param(model, key, default)
        with patch.object(type(self.parameters), 'get_param', recording):
            with self.assertRaises(UserError):
                self.config._credentials()
            self.assertEqual(read_names, [self.key_name])
            read_names.clear()
            form = self.save(apidaze_api_key_input=KEY, apidaze_secret_input=SECRET)
            self.assertEqual(self.config._credentials(), (KEY, SECRET))
            form.action_apidaze_remove_credentials()
            self.assertLessEqual(set(read_names), {self.key_name, self.secret_name})
        self.assertEqual(self.raw(LEGACY_KEY), LEGACY_VALUE)

    # Screen
    def test_the_block_sits_on_the_standard_settings_screen(self):
        arch = self.env['res.config.settings'].with_user(self.admin).get_view()['arch']
        self.assertIn('name="connect_apidaze_credentials"', arch)
        self.assertIn('action_apidaze_remove_credentials', arch)
        for name in ('apidaze_api_key_input', 'apidaze_secret_input'):
            self.assertRegex(arch, r'<field[^>]*name="%s"[^>]*password="True"' % name)
        config_arch = self.env['connect.apidaze.config'].get_view(
            self.env.ref('connect_apidaze.view_connect_apidaze_config_form').id)['arch']
        self.assertNotIn('name="api_key"', config_arch)

    # Logs
    def test_no_value_reaches_the_logs(self):
        capture = Capture()
        root = logging.getLogger()
        root.addHandler(capture)
        self.addCleanup(root.removeHandler, capture)
        self.addCleanup(root.setLevel, root.level)
        root.setLevel(logging.INFO)
        form = self.save(apidaze_api_key_input=KEY, apidaze_secret_input=SECRET)
        self.config._credentials()
        form.action_apidaze_remove_credentials()
        with self.assertRaises(ValidationError):
            self.form(apidaze_secret_input='vault:' + SECRET)
        text = '\n'.join(capture.lines)
        self.assertTrue(capture.lines, 'nothing was logged, so this proved nothing')
        self.assertNotIn(KEY, text)
        self.assertNotIn(SECRET, text)

    def test_the_capture_sees_a_value_that_is_logged(self):
        capture = Capture()
        root = logging.getLogger()
        root.addHandler(capture)
        self.addCleanup(root.removeHandler, capture)
        self.addCleanup(root.setLevel, root.level)
        root.setLevel(logging.INFO)
        logging.getLogger('odoo.addons.connect_apidaze').info('credentials %s', KEY)
        self.assertIn(KEY, '\n'.join(capture.lines))

    # Neutralize
    def seed_everything(self):
        self.save(apidaze_api_key_input=KEY, apidaze_secret_input=SECRET)
        self.parameters.set_param(LEGACY_KEY, LEGACY_VALUE)
        self.config.write({'enabled': True, 'script_readback_hash': '0' * 64, 'callback_hash': '0' * 64})

    def assert_blank(self):
        self.env.cr.execute("SELECT key, value FROM ir_config_parameter WHERE key LIKE 'connect.apidaze.%%'")
        rows = dict(self.env.cr.fetchall())
        self.assertEqual(set(rows), {self.key_name, self.secret_name, LEGACY_KEY})
        self.assertEqual(set(rows.values()), {''})
        self.env.cr.execute('SELECT enabled, callback_ready, callback_hash '
                            'FROM connect_apidaze_config WHERE id = %s', [self.config.id])
        self.assertEqual(self.env.cr.fetchone(), (False, False, None))

    def test_neutralize_blanks_everything_in_the_new_schema(self):
        self.seed_everything()
        self.assertFalse(column_exists(self.env.cr, 'connect_apidaze_config', 'api_key'))
        self.neutralize()
        self.assert_blank()
        self.assertFalse(self.config.application_hash)
        form = self.form()
        self.assertFalse(form.apidaze_api_key_set or form.apidaze_secret_set)
        with self.assertRaises(UserError):
            self.config._credentials()

    def test_neutralize_runs_on_the_old_schema(self):
        self.seed_everything()
        self.env.flush_all()
        self.env.cr.execute('ALTER TABLE connect_apidaze_config ADD COLUMN IF NOT EXISTS api_key varchar')
        self.env.cr.execute("UPDATE connect_apidaze_config SET api_key = 'filler-' || id")
        self.env.cr.execute('UPDATE connect_apidaze_config SET api_key = %s WHERE id = %s', [LEGACY_API_KEY, self.config.id])
        self.env.cr.execute('ALTER TABLE connect_apidaze_config DROP COLUMN application_hash')
        self.env.cr.execute('ALTER TABLE connect_apidaze_config DROP COLUMN dial_enabled')
        self.env.cr.execute('ALTER TABLE connect_apidaze_config ALTER COLUMN api_key SET NOT NULL')
        with file_open('connect_apidaze/data/neutralize.sql') as sql:
            self.env.cr.execute(sql.read())
        self.assert_blank()
        self.env.cr.execute('SELECT api_key FROM connect_apidaze_config WHERE id = %s', [self.config.id])
        self.assertEqual(self.env.cr.fetchone()[0], 'neutralized-%s' % self.config.id)
        self.env.cr.execute('SELECT count(*) FROM connect_apidaze_config WHERE api_key IS NULL')
        self.assertEqual(self.env.cr.fetchone()[0], 0)


SCREEN_HELPERS = """
    const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
    const wait = async (selector) => {
        for (let i = 0; i < 200; i++) {
            const found = document.querySelector(selector);
            if (found) { return found; }
            await sleep(100);
        }
        throw new Error('Not on the screen: ' + selector);
    };
    const shown = (element) => element && element.offsetParent !== null;
    const state = (name) => document.querySelector('[name="' + name + '"]').innerText.trim();
    const type = (input, value) => {
        input.value = value;
        input.dispatchEvent(new Event('input', {bubbles: true}));
        input.dispatchEvent(new Event('change', {bubbles: true}));
    };
    const open = async () => {
        (await wait('.settings_tab .tab[data-key="connect"]')).click();
        await wait('[name="apidaze_secret_input"] input');
    };
    const check = (ok, what) => { if (!ok) { throw new Error(what); } };
    // Both buttons end in a page reload, which closes the page this code runs in.
    const clickUntilReload = async (element) => {
        window.addEventListener('beforeunload', () => console.log('test successful'));
        element.click();
        await sleep(30000);
        throw new Error('The page did not reload');
    };
"""


@tagged('post_install', '-at_install')
class TestCustodyScreen(HttpCase):
    """The block in a real browser. The web client stores the form, then calls execute."""
    URL = '/odoo/action-base_setup.action_general_configuration'

    def setUp(self):
        super().setUp()

    def run_screen(self, body):
        # Nothing is returned for the browser to await, so a reload does not count as a failure.
        code = 'void (async () => {%s%s\nconsole.log("test successful");})().catch((e) => console.error(e.message));' % (
            SCREEN_HELPERS, body)
        self.browser_js(self.URL, code, login='apidaze_screen_admin')

    def test_save_and_remove_on_the_settings_screen(self):
        # The screen opens on the company's first application. A company of its own has only the one made here,
        # so a copy of a real database and a fresh one run the same test.
        company = self.env['res.company'].create({'name': 'Screen company'})
        new_test_user(self.env, login='apidaze_screen_admin', company_id=company.id,
                      company_ids=[(6, 0, company.ids)],
                      groups='base.group_user,base.group_system,connect.group_user')
        tool = self.env['connect.tool'].create({'name': 'Screen', 'adapter': 'apidaze', 'company_id': company.id})
        config = self.env['connect.apidaze.config'].create({
            'name': 'Screen', 'tool_id': tool.id, 'company_id': company.id})
        parameters = self.env['ir.config_parameter'].sudo()
        key_name = parameter_key(config.customer_identity, 'api_key')
        secret_name = parameter_key(config.customer_identity, 'secret')

        self.run_screen("""
            await open();
            check(state('apidaze_api_key_state') === 'Not saved', 'key starts not saved');
            check(state('apidaze_secret_state') === 'Not saved', 'secret starts not saved');
            const key = document.querySelector('[name="apidaze_api_key_input"] input');
            const secret = document.querySelector('[name="apidaze_secret_input"] input');
            check(key.type === 'password' && secret.type === 'password', 'inputs are masked');
            type(key, '%s');
            type(secret, '%s');
            await clickUntilReload(await wait('.o_form_button_save'));
        """ % (KEY, SECRET))
        self.assertEqual(parameters.get_param(key_name), KEY)
        self.assertEqual(parameters.get_param(secret_name), SECRET)
        self.assertEqual(config.application_hash, digest(KEY))
        self.env.flush_all()
        self.env.cr.execute('SELECT apidaze_api_key_input, apidaze_secret_input FROM res_config_settings '
                            'WHERE apidaze_api_key_input IS NOT NULL OR apidaze_secret_input IS NOT NULL')
        self.assertFalse(self.env.cr.fetchall())

        self.run_screen("""
            await open();
            check(state('apidaze_api_key_state') === 'Saved', 'key shows saved');
            check(state('apidaze_secret_state') === 'Saved', 'secret shows saved');
            check(document.querySelector('[name="apidaze_api_key_input"] input').value === '', 'key is not sent back');
            check(document.querySelector('[name="apidaze_secret_input"] input').value === '', 'secret is not sent back');
            check(!document.body.innerText.includes('%s'), 'no value on the screen');
            (await wait('button[name="action_apidaze_remove_credentials"]')).click();
            await clickUntilReload(await wait('.modal .btn-primary'));
        """ % SECRET)
        config.invalidate_recordset()
        self.assertFalse(parameters.get_param(key_name))
        self.assertFalse(parameters.get_param(secret_name))
        self.assertFalse(config.application_hash)

        self.run_screen("""
            await open();
            check(state('apidaze_secret_state') === 'Not saved', 'secret shows not saved after Remove');
            check(!shown(document.querySelector('button[name="action_apidaze_remove_credentials"]')), 'nothing left to remove');
        """)
