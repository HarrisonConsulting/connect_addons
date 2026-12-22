"""Opt-in Odoo SHELL suite, outside TransactionCase/registry test cursor mode.

Run only on a disposable installed database with provider egress denied:
  odoo shell -d test_apidaze_disposable_<id> --no-http < .../disposable_cursors.py
Rows and journals commit and remain for inspection. Drop the clone afterwards.
On the Connect test rails (scripts/connect_test/README.md), egress is already denied:
  TC_SUBCOMMAND=shell TC_DB=test_apidaze_disposable_<id> $RUN <label> <addons> --no-http < .../disposable_cursors.py
Core/Vault installation and execution are parent-held; this file says nothing about the carrier.
"""
from datetime import timedelta
import importlib
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import ANY, Mock, patch
from uuid import uuid4

import psycopg2

from odoo import api, fields, SUPERUSER_ID
from odoo.exceptions import UserError, ValidationError
from odoo.addons.connect_apidaze.tests.fixtures import (
    SEAT, call_record, child_record, live_carrier, make_endpoint, post_ack)
from odoo.addons.connect_apidaze.tools.client import ProviderError
from odoo.addons.connect_apidaze.tools.dial_policy import CONFIG_CAP
from odoo.addons.connect_apidaze.tools.policy import digest, xml

# `env` is injected by Odoo shell. Refuse normal databases and test cursor wrappers.
registry = env.registry
if not env.cr.dbname.startswith('test_apidaze_disposable_'):
    raise RuntimeError('Requires an explicitly named disposable database.')
if getattr(registry, 'test_cr', None) is not None:
    raise RuntimeError('Run through Odoo shell outside registry test mode.')

ACTION = 'https://odoo.example.invalid/connect_apidaze/xml/script'
SIP = 'owner@sip.example.invalid'


class IndependentCursors(unittest.TestCase):
    def db(self, fn, uid=None):
        with registry.cursor() as cr:
            cr.execute('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')
            result = fn(api.Environment(cr, uid or self.uid, {}))
            cr.commit()
            return result

    def setUp(self):
        suffix = uuid4().hex
        self.key = uuid4().hex + uuid4().hex
        self.sid, self.child = str(uuid4()), str(uuid4())
        self.bearer = 'b' * 43
        self.client = Mock()
        self.client.originate.return_value = post_ack()
        self.client.children.return_value = []
        self.uid = SUPERUSER_ID
        # The fixtures read the shell's environment; what they write there is committed before any other cursor runs.
        self.env = env
        live_carrier(self)
        env.cr.commit()

        def setup(e):
            user = e['res.users'].create({
                'name': 'Disposable APIdaze ' + suffix, 'login': 'apidaze_' + suffix,
                'company_id': e.company.id, 'company_ids': [(6, 0, e.company.ids)],
                'group_ids': [(6, 0, [e.ref('base.group_system').id, e.ref('connect.group_user').id])]})
            connect_user = e['connect.user'].create({'user': user.id})
            tool = e['connect.tool'].create({'name': suffix, 'adapter': 'apidaze', 'company_id': e.company.id})
            e['connect.user.tool'].create({'user_id': connect_user.id, 'tool_id': tool.id, 'use': 'voice'})
            config = e['connect.apidaze.config'].create({
                'name': suffix, 'tool_id': tool.id, 'company_id': e.company.id,
                'application_hash': digest('synthetic_' + suffix), 'callback_hash': digest(self.bearer),
                'script_readback_hash': digest(self.bearer), 'enabled': True})
            seat = make_endpoint(e, {
                'config_id': config.id, 'user_id': user.id, 'endpoint_type': 'sipaccount',
                'identity': SEAT, 'caller_id': '+12025550101', 'approved': True})
            config._turn_on_dialing()
            return user.id, e.company.id, config.id, seat.id
        self.uid, self.company, self.config, self.endpoint = self.db(setup)
        with registry.cursor() as cr:
            e = api.Environment(cr, self.uid, {})
            self.intent_type = type(e['connect.apidaze.intent'])
            self.call_type = type(e['connect.call'])
            self.config_type = type(e['connect.apidaze.config'])
            self.original_client = self.config_type._client
        for p in (patch.object(self.config_type, '_client', return_value=self.client),
                  patch.object(self.config_type, '_placing_client', return_value=self.client)):
            p.start()
            self.addCleanup(p.stop)
        # Prevent accidental real transport even if a production path changes.
        p = patch('requests.Session.send', side_effect=AssertionError('Network prohibited in clone tests'))
        p.start()
        self.addCleanup(p.stop)

    def connected(self):
        """A placed call the carrier has named, through its first verified script fetch."""
        self.originate()
        self.answered(self.client.originate.call_args.args[2])
        self.assertIn('<dial ', self.callback())
        self.client.call.reset_mock()

    def originate(self):
        return self.db(lambda e: e['connect.settings']._apidaze_place_call('+12025550102', self.key))

    def cancel(self):
        return self.db(lambda e: e['connect.settings']._apidaze_end_call(self.key))

    def snapshot(self):
        return self.db(lambda e: e['connect.apidaze.intent'].sudo().search([
            ('key', '=', self.key), ('user_id', '=', self.uid)]).read([
                'sid', 'children', 'stop', 'state', 'cleanup_receipts', 'ledger_done'])[0])

    def callback(self):
        """The first fetch: the SIP phone answering is all it waits for, so this is the script the call dials with."""
        nonce = self.client.originate.call_args.args[2]
        return self.db(lambda e: e['connect.apidaze.intent']._callback(
            self.config, self.bearer, {'session_id': self.sid, 'destination_number': nonce}))

    def absent_after_cleanup(self):
        self.client.children.side_effect = [[child_record(self.child, self.sid)], []]
        self.client.call.side_effect = ProviderError('absent')

    def answered(self, nonce):
        self.client.call.return_value = call_record(self.sid, nonce, SEAT)

    def fetch(self, bearer=None, **params):
        return self.db(lambda e: e['connect.apidaze.intent']._callback(
            self.config, bearer or self.bearer, params))

    def test_submit_holds_no_row_lock_during_post(self):
        seen = []
        def post(*args, **kwargs):
            def probe(e):
                rec = e['connect.apidaze.intent'].sudo().search([
                    ('key', '=', self.key), ('user_id', '=', self.uid)])
                e.cr.execute('SELECT id FROM connect_apidaze_intent WHERE id=%s FOR UPDATE NOWAIT', [rec.id])
            try:
                self.db(probe)
                seen.append('unlocked')
            except Exception as exc:
                seen.append(type(exc).__name__)
            return post_ack()
        self.client.originate.side_effect = post
        self.originate()
        self.assertEqual(seen, ['unlocked'])
        self.assertEqual((self.snapshot()['state'], self.snapshot()['sid']), ('unknown', False))
        self.answered(self.client.originate.call_args.args[2])
        self.assertIn('<dial ', self.callback())
        self.client.call.side_effect = ProviderError('absent')
        self.assertEqual(self.cancel()['state'], 'completed')
        self.client.call.side_effect = None

    def row_free(self):
        """Whether another cursor can take this call's row and its application's right now."""
        def probe(e):
            rec = e['connect.apidaze.intent'].sudo().search([
                ('key', '=', self.key), ('user_id', '=', self.uid)])
            e.cr.execute('SELECT id FROM connect_apidaze_intent WHERE id=%s FOR UPDATE NOWAIT', [rec.id])
            e.cr.execute('SELECT id FROM connect_apidaze_config WHERE id=%s FOR UPDATE NOWAIT', [self.config])
        try:
            self.db(probe)
            return 'unlocked'
        except Exception as exc:
            return type(exc).__name__

    def saved_credentials(self):
        def save(e):
            config = e['connect.apidaze.config'].browse(self.config)
            for name in ('api_key', 'secret'):
                e['ir.config_parameter'].set_param(
                    'connect.apidaze.%s.%s' % (config.customer_identity, name), 'synthetic')
        self.db(save, uid=SUPERUSER_ID)

    def intent_write(self, **values):
        self.db(lambda e: e['connect.apidaze.intent'].sudo().search([
            ('key', '=', self.key), ('user_id', '=', self.uid)]).write(values), uid=SUPERUSER_ID)

    def test_no_row_lock_is_held_during_the_script_get(self):
        self.originate()
        nonce = self.client.originate.call_args.args[2]
        seen = []
        record = call_record(self.sid, nonce, '12025555073')

        def get(sid):
            seen.append(self.row_free())
            return record
        self.client.call.side_effect = get
        self.assertIn('<dial ', self.callback())
        self.assertEqual(seen, ['unlocked'])

    def test_no_row_lock_is_held_while_the_crons_ask_the_carrier(self):
        self.connected()
        self.saved_credentials()
        seen = []

        def get(sid):
            seen.append(self.row_free())
            raise ProviderError('absent')

        def delete(sid):
            seen.append(self.row_free())

        def children(sid):
            seen.append(self.row_free())
            return []
        self.client.children.side_effect = children
        self.client.hangup.side_effect = delete
        self.client.call.side_effect = get
        self.intent_write(deadline=fields.Datetime.now() - timedelta(seconds=1))
        self.db(lambda e: e['connect.apidaze.intent']._cron_reap_calls(), uid=SUPERUSER_ID)
        self.assertTrue(seen)
        self.assertEqual(set(seen), {'unlocked'})
        self.assertEqual(self.snapshot()['state'], 'completed')

    def test_no_row_lock_is_held_while_cancel_asks_the_carrier(self):
        self.connected()
        seen = []

        def get(sid):
            seen.append(self.row_free())
            raise ProviderError('absent')
        self.client.call.side_effect = get
        self.assertEqual(self.cancel()['state'], 'completed')
        self.assertEqual(set(seen), {'unlocked'})

    def incoming_line(self, route=None):
        """A number on this application, assigned to this person, and a call to it whose first fetch was held.

        ROUTE, when given, shapes the number before that fetch, since the first fetch fixes the steps a call walks.
        The next incoming_fetch is the carrier's fetch after the hold, the one that rings.
        """
        def assign(e):
            numbers = e['connect.apidaze.number']
            config = e['connect.apidaze.config'].browse(self.config)
            numbers._apply_listed(config, ['+12025550199'])
            numbers.search([('config_id', '=', self.config)]).write({'user_ids': [(6, 0, [self.uid])]})
            if route:
                route(e)
        self.db(assign, uid=SUPERUSER_ID)
        module = importlib.import_module('odoo.addons.connect_apidaze.models.inbound')
        for p in (patch.object(self.config_type, '_credentials', return_value=('synthetic', 'synthetic')),
                  patch.object(module, 'Client', return_value=self.client)):
            p.start()
            self.addCleanup(p.stop)
        self.client.call.return_value = call_record(self.sid, '12025550199', '13125550111')
        self.assertIn('<wait>', self.incoming_fetch())
        self.assertFalse(self.client.call.called)

    def incoming_fetch(self):
        return self.db(lambda e: e['connect.apidaze.intent']._callback(
            self.config, self.bearer, {'session_id': self.sid, 'destination_number': '12025550199'}))

    def test_two_incoming_fetches_at_once_ring_once(self):
        self.incoming_line()
        barrier = threading.Barrier(2)
        record = self.client.call.return_value

        def get(sid):
            barrier.wait(timeout=10)  # Both are past the first check and neither holds a lock.
            return record
        self.client.call.side_effect = get
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.incoming_fetch) for _ in range(2)]
            scripts = [f.result(timeout=30) for f in futures]
        self.assertEqual(sum('<dial ' in script for script in scripts), 1, scripts)
        self.assertEqual(self.db(lambda e: e['connect.apidaze.inbound'].sudo().search_count(
            [('sid', '=', self.sid)])), 1)

    def test_taking_a_number_away_during_the_incoming_get_stops_the_dial(self):
        self.incoming_line()
        record = self.client.call.return_value

        def get(sid):
            # This commits from another cursor, so a lock held across the GET would hang here.
            self.db(lambda e: e['connect.apidaze.number'].search([('config_id', '=', self.config)]).write(
                {'user_ids': [(5,)]}), uid=SUPERUSER_ID)
            return record
        self.client.call.side_effect = get
        self.assertEqual(self.incoming_fetch(), xml())
        self.assertEqual(self.db(lambda e: e['connect.apidaze.inbound'].sudo().search(
            [('sid', '=', self.sid)]).read(['state', 'ending'])[0]), {'id': ANY, 'state': 'closed', 'ending': 'refused'})

    def test_no_row_lock_is_held_while_the_crons_ask_about_an_incoming_call(self):
        self.incoming_line()
        self.saved_credentials()
        self.assertIn('<dial ', self.incoming_fetch())
        seen = []

        def row_free():
            with registry.cursor() as cr:
                try:
                    cr.execute('SELECT id FROM connect_apidaze_inbound WHERE sid=%s FOR UPDATE NOWAIT', [self.sid])
                    return 'unlocked'
                except psycopg2.errors.LockNotAvailable:
                    return 'locked'

        def get(sid):
            seen.append(row_free())
            raise ProviderError('absent')

        def children(sid):
            seen.append(row_free())
            return []
        self.client.call.side_effect = get
        self.client.children.side_effect = children
        self.db(lambda e: e['connect.apidaze.intent']._cron_poll_calls(), uid=SUPERUSER_ID)
        self.assertTrue(seen)
        self.assertEqual(set(seen), {'unlocked'})
        self.assertEqual(self.db(lambda e: e['connect.apidaze.inbound'].sudo().search(
            [('sid', '=', self.sid)]).read(['state', 'ledger_done'])[0])['ledger_done'], True)

    def incoming_flow(self):
        """A call to a number whose callflow rings this person, then forwards, rung on its first step."""
        def build(e):
            flow = e['connect.apidaze.callflow'].create({'name': 'Disposable', 'config_id': self.config})
            steps = e['connect.apidaze.callflow.step']
            steps.create({'callflow_id': flow.id, 'sequence': 1, 'kind': 'person', 'user_id': self.uid})
            steps.create({'callflow_id': flow.id, 'sequence': 2, 'kind': 'forward', 'forward_to': '+13125550144'})
            e['connect.apidaze.number'].search([('config_id', '=', self.config)]).callflow_id = flow
        self.incoming_line(route=build)
        self.assertIn('<dial ', self.incoming_fetch())

    def no_answer_fetch(self):
        return self.db(lambda e: e['connect.apidaze.intent']._callback(
            self.config, self.bearer, {'session_id': self.sid, 'destination_number': '12025550199',
                                       'bridge_status': 'NO_ANSWER'}))

    def test_two_no_answer_fetches_at_once_move_the_call_once(self):
        self.incoming_flow()
        barrier = threading.Barrier(2)
        record = self.client.call.return_value

        def get(sid):
            barrier.wait(timeout=10)  # Both are past the first check and neither holds a lock.
            return record
        self.client.call.side_effect = get
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.no_answer_fetch) for _ in range(2)]
            scripts = [f.result(timeout=30) for f in futures]
        self.assertEqual(sum('<dial ' in script for script in scripts), 1, scripts)
        row = self.db(lambda e: e['connect.apidaze.inbound'].sudo().search(
            [('sid', '=', self.sid)]).read(['stage', 'forward_legs'])[0])
        self.assertEqual((row['stage'], row['forward_legs']), (1, 1))

    def test_no_row_lock_is_held_while_a_no_answer_fetch_asks_the_carrier(self):
        self.incoming_flow()
        record = self.client.call.return_value

        def get(sid):
            # This commits from another cursor, so a lock held across the GET would hang here.
            self.db(lambda e: e['connect.apidaze.inbound'].sudo().search([('sid', '=', self.sid)]).write(
                {'stage_fetches': 0}), uid=SUPERUSER_ID)
            self.db(lambda e: e['connect.apidaze.callflow.step'].sudo().search(
                [('kind', '=', 'forward'), ('callflow_id.config_id', '=', self.config)]).unlink(), uid=SUPERUSER_ID)
            return record
        self.client.call.side_effect = get
        self.assertEqual(self.no_answer_fetch(), xml())
        self.assertEqual(self.db(lambda e: e['connect.apidaze.inbound'].sudo().search(
            [('sid', '=', self.sid)]).forward_legs), 0)

    def test_two_fetches_at_once_dial_once_and_leave_the_call_up(self):
        self.originate()
        nonce = self.client.originate.call_args.args[2]
        barrier = threading.Barrier(2)
        record = call_record(self.sid, nonce, '12025555073')

        def get(sid):
            barrier.wait(timeout=10)  # Both are past the first lock and neither holds a row.
            return record
        self.client.call.side_effect = get
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.callback) for _ in range(2)]
            scripts = [f.result(timeout=30) for f in futures]
        self.assertEqual(sum('<dial ' in script for script in scripts), 1, scripts)
        self.assertEqual(self.client.call.call_count, 2)
        durable = self.snapshot()
        self.assertEqual((durable['state'], durable['sid'], durable['stop']), ('dialing', self.sid, False))

    def test_a_cancel_committed_during_the_get_stops_the_dial(self):
        self.originate()
        nonce = self.client.originate.call_args.args[2]
        record = call_record(self.sid, nonce, '12025555073')

        def get(sid):
            self.cancel()  # Runs to the end on its own cursors: a held row would deadlock this.
            return record
        self.client.call.side_effect = get
        self.assertEqual(self.callback(), xml())
        durable = self.snapshot()
        self.assertEqual((durable['state'], durable['sid'], durable['stop']), ('cancel_pending', self.sid, True))

    def test_the_rate_limit_holds_across_cursors(self):
        limit = 5
        self.originate()
        self.client.call.side_effect = ProviderError('unknown')
        keys = []

        def another_intent(e):
            rec = e['connect.apidaze.intent'].sudo().search([('key', '=', self.key), ('user_id', '=', self.uid)])
            for n in range(12):
                keys.append(uuid4().hex + uuid4().hex)
                rec.copy({'key': keys[-1], 'nonce_hash': digest('n%042d' % n), 'state': 'unknown', 'sid': False})
        self.db(another_intent, uid=SUPERUSER_ID)
        module = importlib.import_module('odoo.addons.connect_apidaze.models.config')
        barrier = threading.Barrier(12)

        def fetch(n):
            barrier.wait(timeout=10)
            return self.db(lambda e: e['connect.apidaze.intent']._callback(
                self.config, self.bearer, {'session_id': str(uuid4()), 'destination_number': 'n%042d' % n}))
        with patch.object(module, 'SCRIPT_GETS_PER_MINUTE', limit), ThreadPoolExecutor(max_workers=12) as pool:
            futures = [pool.submit(fetch, n) for n in range(12)]
            self.assertTrue(all(f.result(timeout=30) == xml() for f in futures))
        self.assertEqual(self.client.call.call_count, limit)

    def test_callback_before_post_response(self):
        scripts = []
        def post(endpoint, caller, nonce, *args, **kwargs):
            self.answered(nonce)
            scripts.append(self.callback())  # Leg 1 answers before the POST returns.
            return post_ack()
        self.client.originate.side_effect = post
        self.assertEqual(self.originate()['state'], 'dialing')
        self.assertIn('<dial ', scripts[0])
        durable = self.snapshot()
        self.assertEqual((durable['state'], durable['sid']), ('dialing', self.sid))

    def test_duplicate_claim_exactly_one_post(self):
        barrier = threading.Barrier(2)
        def claim():
            barrier.wait(timeout=10)
            return self.originate()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim) for _ in range(2)]
            results = [f.result(timeout=30) for f in futures]
        self.client.originate.assert_called_once()
        self.assertEqual({r['intent_key'] for r in results}, {self.key})
        self.assertFalse(self.snapshot()['sid'])
        self.originate()
        self.client.originate.assert_called_once()

    def test_two_people_cannot_both_take_the_applications_last_call(self):
        def second_person(e):
            user = e['res.users'].create({
                'name': 'Disposable second', 'login': 'apidaze_second_' + uuid4().hex,
                'company_id': e.company.id, 'company_ids': [(6, 0, e.company.ids)],
                'group_ids': [(6, 0, [e.ref('base.group_system').id, e.ref('connect.group_user').id])]})
            connect_user = e['connect.user'].create({'user': user.id})
            config = e['connect.apidaze.config'].browse(self.config)
            e['connect.user.tool'].create({'user_id': connect_user.id, 'tool_id': config.tool_id.id, 'use': 'voice'})
            make_endpoint(e, {
                'config_id': config.id, 'user_id': user.id, 'endpoint_type': 'sipaccount',
                'identity': 'second@sip.example.invalid', 'caller_id': '+12025550103', 'approved': True})
            config.calls_per_config_day = 1
            return user.id
        second = self.db(second_person, uid=SUPERUSER_ID)
        barrier = threading.Barrier(2)

        def claim(uid, key):
            def run(e):
                barrier.wait(timeout=10)
                return e['connect.settings']._apidaze_place_call('+12025550102', key)
            try:
                return self.db(run, uid=uid)['intent_key']
            except UserError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim, uid, uuid4().hex + uuid4().hex) for uid in (self.uid, second)]
            results = [f.result(timeout=30) for f in futures]
        self.client.originate.assert_called_once()
        self.assertEqual(sum(result == CONFIG_CAP for result in results), 1, results)

    def test_cancel_callback_race_committed_fence(self):
        self.connected()
        fenced, callback_done = threading.Event(), threading.Event()
        original = self.intent_type._cleanup_owned
        def pause_after_fence(model, *args):
            fenced.set()
            if not callback_done.wait(15):
                raise AssertionError('Callback did not finish against committed fence')
            return original(model, *args)
        with patch.object(self.intent_type, '_cleanup_owned', pause_after_fence):
            with ThreadPoolExecutor(max_workers=2) as pool:
                cancellation = pool.submit(self.cancel)
                try:
                    self.assertTrue(fenced.wait(10))
                    self.assertTrue(self.snapshot()['stop'])
                    self.assertEqual(pool.submit(self.callback).result(timeout=10), xml())
                    self.client.call.assert_not_called()
                    self.absent_after_cleanup()
                finally:
                    callback_done.set()
                self.assertEqual(cancellation.result(timeout=20)['state'], 'completed')
        self.assertNotEqual(self.snapshot()['state'], 'dialing')

    def test_failure_after_child_journal_commit(self):
        self.connected()
        self.client.children.return_value = [child_record(self.child, self.sid)]
        self.client.hangup.side_effect = RuntimeError('worker failure after discovery commit')
        with self.assertRaises(RuntimeError):
            self.cancel()
        durable = self.snapshot()
        self.assertEqual(durable['children'], [self.child])
        self.assertTrue(durable['stop'])
        # A fresh cursor reads an empty Json field as False: Odoo stores an empty value as NULL.
        self.assertFalse(durable['cleanup_receipts'])
        self.client.hangup.assert_called_once_with(self.child)
        self.client.hangup.side_effect = None
        self.client.children.return_value = []
        self.client.call.side_effect = ProviderError('absent')
        self.assertEqual(self.cancel()['state'], 'completed')
        self.assertEqual(self.snapshot()['cleanup_receipts'], {self.child: 'absent', self.sid: 'absent'})

    def test_ledger_failure_after_cleanup_and_one_core_call_after_retry(self):
        self.connected()
        self.absent_after_cleanup()
        original = self.call_type.process_call_event
        seen = []
        def fail_after_core_write(model, channel, *args, **kwargs):
            result = original(model, channel, *args, **kwargs)
            seen.append(result)
            raise RuntimeError('publication failed after real core write')
        with patch.object(self.call_type, 'process_call_event', fail_after_core_write):
            self.assertEqual(self.cancel()['state'], 'completed')
        self.assertTrue(seen, 'The real core processor must have been invoked')
        durable = self.snapshot()
        self.assertEqual(durable['cleanup_receipts'], {self.child: 'absent', self.sid: 'absent'})
        self.assertFalse(durable['ledger_done'])
        self.assertFalse(self.db(lambda e: e['connect.channel'].sudo().search_count([
            ('sid', 'in', [self.sid, self.child])])))
        deletes = list(self.client.hangup.call_args_list)
        self.cancel()  # Production publication retry, no manually seeded completion.
        self.cancel()
        self.assertEqual(self.client.hangup.call_args_list, deletes)
        self.assertTrue(self.snapshot()['ledger_done'])
        def ledger(e):
            channels = e['connect.channel'].sudo().search([('sid', 'in', [self.sid, self.child])])
            self.assertEqual(set(channels.mapped('sid')), {self.sid, self.child})
            calls = channels.mapped('call')
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls.status, 'completed')
            self.assertEqual(calls.apidaze_intent_id.key, self.key)
            parent = channels.filtered(lambda ch: ch.sid == self.sid)
            child = channels - parent
            self.assertEqual(child.parent_channel, parent)
            self.assertEqual(parent.caller_user.id, self.uid)
        self.db(ledger)

    def dialing_with_stored_child(self):
        self.originate()
        self.answered(self.client.originate.call_args.args[2])
        self.assertIn('<dial ', self.callback())
        self.db(lambda e: e['connect.apidaze.intent'].sudo().search([
            ('key', '=', self.key), ('user_id', '=', self.uid)]).write({'children': [self.child]}))

    def reconcile(self):
        return self.db(lambda e: e['connect.apidaze.intent']._reconcile(self.key, e.company.id))

    def test_reconcile_completes_ended_call_whose_children_are_absent(self):
        self.dialing_with_stored_child()
        self.client.children.side_effect = ProviderError('absent')
        self.client.call.side_effect = ProviderError('absent')
        self.assertEqual(self.reconcile()['state'], 'completed')
        durable = self.snapshot()
        self.assertEqual(durable['children'], [self.child])
        self.assertTrue(durable['ledger_done'])
        self.assertEqual(self.db(lambda e: e['connect.channel'].sudo().search_count([
            ('sid', 'in', [self.sid, self.child])])), 2)

    def test_reconcile_keeps_dialing_while_parent_lives_or_children_unknown(self):
        self.dialing_with_stored_child()
        self.client.children.side_effect = ProviderError('absent')
        self.assertEqual(self.reconcile()['state'], 'dialing')
        self.client.children.side_effect = ProviderError('unknown')
        self.client.call.side_effect = ProviderError('absent')
        self.assertEqual(self.reconcile()['state'], 'dialing')
        self.assertEqual(self.snapshot()['children'], [self.child])

    def typed_form(self):
        self.admin = self.db(lambda e: e.ref('base.user_admin').id)
        return self.db(lambda e: e['res.config.settings'].create({
            'apidaze_config_id': self.config, 'apidaze_secret_input': 'typed-synthetic',
        }).id, uid=self.admin)

    def stored_inputs(self, form):
        def read(e):
            e.cr.execute('SELECT apidaze_api_key_input, apidaze_secret_input '
                         'FROM res_config_settings WHERE id = %s', [form])
            return e.cr.fetchone()
        return self.db(read)

    def execute(self, form):
        return self.db(lambda e: e['res.config.settings'].browse(form).execute(), uid=self.admin)

    def test_settings_save_commits_the_parameter_and_blanks_the_form(self):
        form = self.typed_form()
        self.assertEqual(self.stored_inputs(form), (None, 'typed-synthetic'))
        self.execute(form)
        self.assertEqual(self.stored_inputs(form), (None, None))
        identity = self.db(lambda e: e['connect.apidaze.config'].browse(self.config).customer_identity)
        self.assertEqual(self.db(lambda e: e['ir.config_parameter'].sudo().get_param(
            'connect.apidaze.%s.secret' % identity)), 'typed-synthetic')

    def test_settings_refusal_after_the_form_was_stored_leaves_nothing_typed(self):
        form = self.typed_form()
        with patch.object(self.config_type, '_store_credentials', side_effect=ValidationError('Refused')):
            with self.assertRaises(ValidationError):
                self.execute(form)
        self.assertEqual(self.stored_inputs(form), (None, None))

    def test_settings_failure_after_blanking_leaves_nothing_typed_and_no_parameter(self):
        form = self.typed_form()
        identity = self.db(lambda e: e['connect.apidaze.config'].browse(self.config).customer_identity)
        with self.db(lambda e: patch.object(type(e['res.config']), 'next', side_effect=UserError('Later failure'))):
            with self.assertRaises(UserError):
                self.execute(form)
        self.assertEqual(self.stored_inputs(form), (None, None))
        self.assertFalse(self.db(lambda e: e['ir.config_parameter'].sudo().get_param(
            'connect.apidaze.%s.secret' % identity)))

    def test_settings_retried_failure_keeps_the_inputs_for_the_retry(self):
        form = self.typed_form()
        with patch.object(self.config_type, '_store_credentials',
                          side_effect=psycopg2.errors.SerializationFailure('retry')):
            with self.assertRaises(psycopg2.errors.SerializationFailure):
                self.execute(form)
        self.assertEqual(self.stored_inputs(form), (None, 'typed-synthetic'))
        self.execute(form)
        self.assertEqual(self.stored_inputs(form), (None, None))


result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(IndependentCursors))
if not result.wasSuccessful():
    raise RuntimeError('Disposable APIdaze cursor acceptance failed')
