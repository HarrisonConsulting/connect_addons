# -*- coding: utf-8 -*-
"""What reaches the switch when a gateway is saved.

Every save is a committed transaction of its own, as a request is. The switch
is a double that keeps the rules of mod_sofia: a rescan ignores a gateway it
already has, a removed one stays listed until it has signed out, and a restart
or a second command during a first one is recorded.
"""
import importlib.util
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from odoo import SUPERUSER_ID, api
from odoo.exceptions import AccessError, UserError
from odoo.modules.registry import DummyRLock, Registry
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

LOGGER = 'odoo.addons.connect_freeswitch.models.gateway'
RESCAN = 'profile external rescan'


class Switch:

    def __init__(self, registry):
        self.registry = registry
        self.running = True
        self.error = None
        self.refuse = set()
        self.gateways = {}
        self.leaving = {}
        self.commands = []
        self.busy = 0
        self.most_at_once = 0
        self.guard = threading.Lock()
        self.on_rescan = None
        self.on_start = None

    def _committed(self):
        with self.registry.cursor() as cr:
            gateways = api.Environment(cr, SUPERUSER_ID, {})['connect.freeswitch.gateway'].search([])
            return {gateway.name: str(gateway.generate_sofia_gateway_xml()) for gateway in gateways}

    def rpc(self, _settings, command, args=''):
        if self.error:
            return None, self.error
        with self.guard:
            self.busy += 1
            self.most_at_once = max(self.most_at_once, self.busy)
            self.commands.append(('%s %s' % (command, args)).strip())
        try:
            return self._answer(args), None
        finally:
            with self.guard:
                self.busy -= 1

    def _answer(self, args):
        if not args:
            return '+OK acl reloaded'
        if args == 'status profile external':
            return 'Name external' if self.running else 'Invalid Profile!'
        if args == 'profile external start':
            self.running, self.gateways = True, self._committed()
            if self.on_start:
                self.on_start()
            return 'Reload XML [Success]\nexternal started successfully\n'
        verb, name = args.split()[-2:]
        if verb == 'killgw':
            if name not in self.gateways:
                return '-ERR no such gateway.\n'
            self.gateways.pop(name)
            self.leaving[name] = 2
            return '+OK gateway marked for deletion.\n'
        if verb == 'gwlist':
            listed = list(self.gateways) if name == 'up' else [key for key, left in self.leaving.items() if left]
            if name == 'down':
                self.leaving = {key: left - 1 for key, left in self.leaving.items() if left > 1}
            return ' '.join(listed)
        if args == RESCAN:
            if self.on_rescan:
                self.on_rescan()
            if self.leaving:
                raise AssertionError('Signed in before the old gateway signed out')
            for key, xml in self._committed().items():
                if key not in self.refuse:
                    self.gateways.setdefault(key, xml)
            return 'Reload XML [Success]\n+OK scan complete\n'
        if verb == 'gateway':
            return 'Name %s' % name if name in self.gateways else 'Invalid Gateway!\n'
        raise AssertionError(args)


@tagged('post_install', '-at_install', 'connect_freeswitch', 'gateway')
class TestGatewayLoad(TransactionCase):

    def setUp(self):
        super().setUp()
        Settings = type(self.env['connect.settings'])
        original = Settings.get_param
        self.host = 'fs.example.com'
        self.startPatcher(patch.object(Settings, 'get_param', lambda settings, param, default=False: (
            self.host if param == 'freeswitch_xmlrpc_host' else original(settings, param, default))))
        self.switch = Switch(self.registry)
        self.startPatcher(patch.object(
            Settings, '_freeswitch_rpc', lambda settings, command, args='', timeout=None: (
                self.assertTrue(timeout) or self.switch.rpc(settings, command, args))))
        self.startPatcher(patch('odoo.addons.connect_freeswitch.models.gateway.REMOVAL_PAUSE', 0))
        with self.saved() as env:
            self.kept = env['connect.freeswitch.gateway'].with_context(active_test=False).search([]).ids
            env['connect.freeswitch.gateway']._note_loaded()
        self.switch.gateways = self.switch._committed()
        self.addCleanup(self._remove)

    def _remove(self):
        self.switch.error, self.host = None, False
        with self.saved() as env:
            env['connect.freeswitch.gateway'].with_context(active_test=False).search(
                [('id', 'not in', self.kept)]).unlink()
            env['connect.freeswitch.gateway']._note_loaded()

    @contextmanager
    def saved(self, uid=SUPERUSER_ID):
        """One request: a transaction of its own that commits at the end."""
        with self.registry.cursor() as cr:
            yield api.Environment(cr, uid, {})

    def _create(self, *names, **values):
        with self.saved() as env:
            return env['connect.freeswitch.gateway'].create([
                {'name': name, 'proxy': 'sip.example.com', **values} for name in names]).ids

    def _write(self, ids, uid=SUPERUSER_ID, **values):
        with self.saved(uid) as env:
            env['connect.freeswitch.gateway'].browse(ids).write(values)

    def _assert_current(self):
        self.assertEqual(self.switch.gateways, self.switch._committed())

    def test_a_new_gateway_is_added_without_a_restart(self):
        self._create('load-a')
        self.assertEqual(self.switch.commands.count('sofia ' + RESCAN), 1)
        self.assertFalse([command for command in self.switch.commands if 'restart' in command])
        self._assert_current()

    def test_nothing_is_sent_before_the_commit_and_once_for_a_transaction(self):
        ids = self._create('load-a', 'load-b')
        self.switch.commands.clear()
        with self.saved() as env:
            for gateway in env['connect.freeswitch.gateway'].browse(ids):
                gateway.proxy = 'sip2.example.com'
                gateway.expire_seconds = 600
            env['connect.freeswitch.gateway'].create({'name': 'load-c', 'proxy': 'sip.example.com'})
            env.flush_all()
            self.assertEqual(self.switch.commands, [])
        self.assertEqual(self.switch.commands.count('sofia ' + RESCAN), 1)
        self._assert_current()

    def test_a_change_touches_only_its_own_gateway(self):
        first, _second = self._create('load-a', 'load-b')
        self.switch.commands.clear()
        self._write([first], proxy='sip2.example.com')
        self.assertEqual([command for command in self.switch.commands if 'killgw' in command],
                         ['sofia profile external killgw load-a'])
        self._assert_current()

    def test_a_save_that_changes_nothing_sends_nothing(self):
        ids = self._create('load-a')
        self.switch.commands.clear()
        self._write(ids, proxy='sip.example.com', active=True)
        self._write(ids, inbound_ips=False)
        self.assertFalse([command for command in self.switch.commands if command.startswith('sofia')])

    def test_archive_rename_and_delete(self):
        first, second = self._create('load-a', 'load-b')
        self._write([first], active=False)
        self.assertNotIn('load-a', self.switch.gateways)
        self._write([first], active=True)
        self.assertIn('load-a', self.switch.gateways)
        self._write([second], name='load-c')
        self.assertNotIn('load-b', self.switch.gateways)
        self._assert_current()
        self.switch.commands.clear()
        with self.saved() as env:
            env['connect.freeswitch.gateway'].browse([first, second]).unlink()
        self.assertNotIn('sofia ' + RESCAN, self.switch.commands)
        self._assert_current()

    def test_a_profile_that_is_not_loaded_is_started(self):
        self.switch.running = False
        self._create('load-a')
        self.assertIn('sofia profile external start', self.switch.commands)
        self.assertNotIn('sofia ' + RESCAN, self.switch.commands)
        self._assert_current()
        self.switch.commands.clear()
        with self.saved() as env:
            env['connect.freeswitch.gateway']._load_in_turn()
        self.assertEqual(self.switch.commands, [])

    def test_a_save_during_the_start_is_still_sent(self):
        ids = self._create('load-a')
        self.switch.running = False

        def saved_meanwhile():
            self.switch.on_start = None
            with self.registry.cursor() as cr:
                cr.execute("UPDATE connect_freeswitch_gateway SET proxy = 'sip3.example.com' WHERE id = %s", ids)

        self.switch.on_start = saved_meanwhile
        self._write(ids, proxy='sip2.example.com')
        self.assertIn('sip2.example.com', self.switch.gateways['load-a'])
        with self.saved() as env:
            self.assertFalse(env['connect.freeswitch.gateway']._load_in_turn())
        self.assertIn('sip3.example.com', self.switch.gateways['load-a'])

    def _press_load_again(self, ids, uid=SUPERUSER_ID):
        with self.saved(uid) as env:
            env['connect.freeswitch.gateway'].browse(ids).action_load_again()

    def test_load_again_sends_a_gateway_that_did_not_change(self):
        first, second = self._create('load-a', 'load-b')
        self.switch.gateways['load-a'] = 'older settings'
        self.switch.commands.clear()
        with patch.object(type(self.env['connect.settings']), 'connect_notify') as notify:
            self._press_load_again([first])
        self.assertEqual([command for command in self.switch.commands if 'killgw' in command],
                         ['sofia profile external killgw load-a'])
        self.assertEqual(self.switch.commands.count('reloadacl'), 1)
        self.assertIn('load-a', notify.call_args.args[0])
        self.assertFalse(notify.call_args.kwargs['warning'])
        self._assert_current()
        self._write([second], active=False)
        self.switch.gateways['load-b'] = 'left behind'
        self._press_load_again([second])
        self._assert_current()

    def test_load_again_is_for_administrators_with_a_switch(self):
        ids = self._create('load-a')
        with self.saved() as env:
            uid = new_test_user(env, login='gateway-reader', groups='base.group_user,connect.group_user').id
        self.addCleanup(self._remove_user, uid)
        with self.assertRaises(AccessError):
            self._press_load_again(ids, uid)
        self.host = False
        with self.assertRaises(UserError):
            self._press_load_again(ids)

    def test_saves_from_two_workers_wait_for_each_other(self):
        """The first load is under way when two more saves commit; one more load brings both."""
        ids = self._create('load-a', 'load-b')
        self.switch.commands.clear()
        started, errors = threading.Event(), []

        def slow():
            self.switch.on_rescan = None
            started.set()
            deadline = time.monotonic() + 20
            while self._waiting() < 2 and time.monotonic() < deadline:
                time.sleep(0.05)

        def save(record_id, proxy):
            try:
                self._write([record_id], proxy=proxy)
            except Exception as error:
                errors.append(error)

        # The test runner holds the registry lock, which each worker takes for a moment.
        self.startPatcher(patch.object(Registry, '_lock', DummyRLock()))
        self.switch.on_rescan = slow
        workers = [threading.Thread(target=save, args=(ids[0], 'sip2.example.com'))]
        workers[0].start()
        self.assertTrue(started.wait(20), errors)
        workers += [threading.Thread(target=save, args=(record_id, 'sip3.example.com')) for record_id in ids]
        for worker in workers[1:]:
            worker.start()
        for worker in workers:
            worker.join(60)
        self.assertEqual(errors, [])
        self.assertEqual(self.switch.most_at_once, 1)
        self.assertEqual(self.switch.commands.count('sofia ' + RESCAN), 2)
        self._assert_current()
        self.assertTrue(all('sip3.example.com' in self.switch.gateways[name] for name in ('load-a', 'load-b')))

    def _waiting(self):
        self.env.cr.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND classid = 3")
        return self.env.cr.fetchone()[0]

    def test_a_failure_reaches_the_person_who_saved_and_is_tried_again(self):
        ids = self._create('load-a')
        with self.saved() as env:
            uid = new_test_user(env, login='gateway-saver', groups='base.group_user,connect.group_admin').id
        self.addCleanup(self._remove_user, uid)
        Settings = type(self.env['connect.settings'])
        for error, refuse, said in (('UNREACHABLE', (), 'unreachable'), (None, ('load-a',), 'load-a')):
            with self.subTest(said=said), patch.object(Settings, 'connect_notify') as notify, \
                    self.assertLogs(LOGGER, 'ERROR'):
                self.switch.error, self.switch.refuse = error, set(refuse)
                self._write(ids, uid, proxy='%s.example.com' % said)
                self.assertEqual(notify.call_args.kwargs['notify_uid'], uid)
                self.assertTrue(notify.call_args.kwargs['warning'])
                self.assertIn(said, notify.call_args.args[0])
                self.assertIn('line may be down', notify.call_args.args[0])
            with self.saved() as env:
                self.assertEqual(env['connect.freeswitch.gateway'].browse(ids).proxy, '%s.example.com' % said)
        self.switch.refuse = set()
        self._write(ids, proxy='load-a.example.com')
        self._assert_current()

    def test_a_change_is_sent_again_when_the_switch_fell_silent_midway(self):
        """The rescan runs but its answer is lost; going back to the earlier settings still reaches the switch."""
        ids = self._create('load-a')

        def silent():
            self.switch.on_rescan = None
            self.switch.error = 'UNREACHABLE'

        for values in ({'proxy': 'sip2.example.com'}, {'proxy': 'sip.example.com'}):
            self.switch.on_rescan = silent
            with mute_logger(LOGGER):
                self._write(ids, **values)
            self.switch.error = None
            self._write(ids, proxy='sip.example.com')
            self._assert_current()
        self.switch.on_rescan = silent
        with mute_logger(LOGGER):
            added = self._create('load-b')
        self.switch.error = None
        self.assertIn('load-b', self.switch.gateways)
        with self.saved() as env:
            env['connect.freeswitch.gateway'].browse(added).unlink()
        self.assertNotIn('load-b', self.switch.gateways)

    def _remove_user(self, uid):
        with self.saved() as env:
            user = env['res.users'].browse(uid)
            partner = user.partner_id
            user.unlink()
            partner.unlink()

    def test_an_unexpected_error_is_told_and_frees_the_turn(self):
        ids = self._create('load-a')
        Settings = type(self.env['connect.settings'])
        with patch.object(Settings, 'connect_notify') as notify, mute_logger(LOGGER), \
                patch.object(self.switch, 'rpc', side_effect=ValueError('broken')):
            self._write(ids, proxy='sip2.example.com')
        self.assertTrue(notify.called)
        self._write(ids, proxy='sip3.example.com')
        self._assert_current()

    def test_no_switch_is_asked_when_none_is_set(self):
        self.host = False
        with patch.object(type(self.env['connect.settings']), 'connect_notify') as notify:
            self._create('load-a')
        self.assertEqual((self.switch.commands, notify.called), ([], False))

    def test_the_upgrade_does_not_reload_gateways_the_switch_has(self):
        path = Path(__file__).parents[1] / 'migrations' / '19.0.2.2.12' / 'post-migrate.py'
        spec = importlib.util.spec_from_file_location('connect_freeswitch_loaded_migration', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        first, _second = self._create('load-a', 'load-b')
        with self.saved() as env:
            env['connect.freeswitch.gateway.loaded'].search([]).unlink()
            module.migrate(env.cr, '19.0.2.2.11')
        self.switch.commands.clear()
        self._write([first], proxy='sip2.example.com')
        self.assertEqual([command for command in self.switch.commands if 'killgw' in command],
                         ['sofia profile external killgw load-a'])

    def test_inbound_ips_reload_the_acl_on_commit(self):
        self._create('load-a')
        self.assertNotIn('reloadacl', self.switch.commands)
        ids = self._create('load-b', inbound_ips='185.3.68.0/24')
        self.assertEqual(self.switch.commands.count('reloadacl'), 1)
        self.switch.error = 'UNREACHABLE'
        with patch.object(type(self.env['connect.settings']), 'connect_notify') as notify:
            self._write(ids, inbound_ips='185.3.69.0/24')
        self.assertIn('inbound IPs', notify.call_args.args[0])

    def test_an_inbound_address_without_a_mask_is_one_host(self):
        gateway = self.env['connect.freeswitch.gateway'].create({
            'name': 'gw5', 'proxy': 'sip.example.com',
            'inbound_ips': '212.51.140.20\n185.3.68.0/24\n\n2001:db8::1'})
        self.assertEqual(
            [entry['ip'] for entry in gateway._get_all_acl_ips() if entry['gateway'] == gateway.name],
            ['212.51.140.20/32', '185.3.68.0/24', '2001:db8::1/128'])
