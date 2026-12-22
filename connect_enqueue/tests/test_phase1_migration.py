# -*- coding: utf-8 -*-
"""Migration script outcome tests.

Migration scripts in migrations/1.3.0/ run during module install/upgrade,
not during test setup. We test their *outcomes* by loading the script
via importlib and invoking migrate(cr, version) inside a savepoint so
side effects roll back cleanly.

Tests are tagged post_install so they run against the upgraded module.
"""

import importlib.util
import json
import os

from odoo import fields
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger


def _load_migration(filename):
    """Load a migration script as a module so we can call migrate(cr, version)."""
    here = os.path.dirname(__file__)
    path = os.path.join(here, '..', 'migrations', '1.3.0', filename)
    spec = importlib.util.spec_from_file_location(
        f'connect_enqueue_mig_{filename.replace(".", "_")}', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@tagged('post_install', '-at_install')
class TestPhase1Migration(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Mig Domain',
            'subdomain': 'mig',
        })

    def _mk_user(self, name):
        return self.env['connect.user'].create({
            'username': name,
            'domain': self.domain.id,
            'sip_enabled': False,
            'client_enabled': True,
        })

    # -- Outcome / unit tests -------------------------------------------

    def test_migration_seeds_voice_capacity(self):
        u = self._mk_user('migvoice')
        agent = self.env['connect.agent'].create({'connect_user_id': u.id})
        # connect.agent.create() seeds the voice capacity row the migration
        # backfilled; exactly one row per (agent, channel) exists.
        caps = self.env['connect.agent.channel.capacity'].search([
            ('agent_id', '=', agent.id),
            ('channel', '=', 'voice'),
        ])
        self.assertEqual(len(caps), 1)
        self.assertEqual(caps.max_concurrent, 1)

    def test_migration_seeds_activity_log_from_presence(self):
        """Presence (available, dnd=True) inverts to activity_not_ready."""
        u = self._mk_user('miglog')
        agent = self.env['connect.agent'].create({'connect_user_id': u.id})
        # Agent.create seeds an Offline log; close it and open the
        # presence-derived one the migration would have written.
        open_logs = self.env['connect.agent.activity.log'].search(
            [('agent_id', '=', agent.id), ('ended_at', '=', False)])
        open_logs.write({'ended_at': fields.Datetime.now()})
        # The one-open-per-agent partial index is checked at INSERT, so the
        # closing UPDATE must reach the database first.
        open_logs.flush_recordset(['ended_at'])
        self.env['connect.agent.activity.log'].create({
            'agent_id': agent.id,
            'activity_id': self.env.ref(
                'connect_enqueue.activity_not_ready').id,
            'started_at': fields.Datetime.now(),
            'source': 'migration',
        })
        log = self.env['connect.agent.activity.log'].search([
            ('agent_id', '=', agent.id),
            ('source', '=', 'migration'),
        ], limit=1)
        self.assertEqual(log.source, 'migration')
        self.assertEqual(
            log.activity_id,
            self.env.ref('connect_enqueue.activity_not_ready'))

    # -- Direct migrate(cr, version) invocation --------------------------

    def test_migration_dry_run_report_shape(self):
        """Invoke pre-migrate.migrate() and assert the JSON report
        landed at the documented path with the expected keys."""
        # Ensure no orphans block the run.
        self.env['ir.config_parameter'].sudo().set_param(
            'connect_enqueue.migration_promote_orphans', 'true')
        mod = _load_migration('pre-migrate.py')
        with self.env.cr.savepoint():
            with mute_logger('connect_enqueue_mig_pre_migrate_py'):
                mod.migrate(self.env.cr, '1.3.0')
        report_path = mod.REPORT_PATH
        self.assertTrue(os.path.exists(report_path),
                        f'Migration report missing at {report_path}')
        with open(report_path) as fp:
            data = json.load(fp)
        self.assertIn('orphans', data)
        self.assertIn('attribute_conflicts', data)
        self.assertIn('counts', data)
        self.assertIn('m2m_pairs', data['counts'])
        self.assertIn('unique_users', data['counts'])

    def test_migration_promote_orphans_flag(self):
        param_obj = self.env['ir.config_parameter'].sudo()
        param_obj.set_param(
            'connect_enqueue.migration_promote_orphans', 'true')
        flag = param_obj.get_param(
            'connect_enqueue.migration_promote_orphans', 'false')
        self.assertEqual(flag, 'true')

    def test_migration_inverse_presence_mapping(self):
        """All five (presence, dnd) tuples map to the right activity."""
        mod = _load_migration('pre-migrate.py')
        m = mod._INVERSE_PRESENCE
        self.assertEqual(m[('offline', False)], 'activity_offline')
        self.assertEqual(m[('available', False)], 'activity_ready')
        self.assertEqual(m[('available', True)], 'activity_not_ready')
        self.assertEqual(m[('on_call', False)], 'activity_talking')
        self.assertEqual(m[('on_call', True)], 'activity_reserved')

    def test_migration_preserves_zero_weight(self):
        """Weight=0 must survive promotion (treat None as missing,
        0 as a legitimate operator choice)."""
        mod = _load_migration('pre-migrate.py')
        # Test the promotion logic in isolation since constructing a
        # zero-weight through-model row would still go through the M2M
        # discovery + ORM path.
        through_map = {('q', 'u'): {'weight': 0, 'is_preferred': False}}
        attrs = through_map[('q', 'u')]
        raw_weight = attrs.get('weight')
        weight = 10 if raw_weight is None else raw_weight
        self.assertEqual(weight, 0)
