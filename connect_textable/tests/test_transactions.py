"""Opt-in destructive integration gate on an explicitly named disposable DB.

Unlike TextableSendCase, never enter registry test mode: all owned and caller
cursors must be independent real PostgreSQL transactions.
"""
import os
from contextlib import ExitStack
from unittest.mock import patch
from uuid import uuid4

from odoo import api, SUPERUSER_ID
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged
from odoo.tools import config

from .common import (TextableFixtureMixin, FakeTextable, CONTACT, SENDER_A,
                     TEXTABLE_USER_A, ORG_ID)


@tagged('-standard', 'post_install', '-at_install', 'textable_transactions')
class TestIndependentTransactions(TransactionCase):
    def test_send_publication_rollback_and_echo_orders(self):
        database = os.environ.get('TEXTABLE_TEST_DATABASE')
        socket = os.environ.get('TEXTABLE_TEST_PGHOST')
        self.assertTrue(database and database.startswith('textable_isolated_'),
                        'Explicit disposable TEXTABLE_TEST_DATABASE=textable_isolated_* required')
        self.assertTrue(socket and socket.startswith('/'), 'Explicit Unix socket required')
        self.assertEqual(self.env.cr.dbname, database)
        self.assertEqual(config['db_host'], socket)
        self.assertFalse(getattr(self.registry, 'test_cr', None),
                         'Independent transactions cannot run in registry test mode')
        with ExitStack() as stack:
            setup = stack.enter_context(self.registry.cursor())
            fixture = type('CommittedFixture', (TextableFixtureMixin,), {
                'env': api.Environment(setup, SUPERUSER_ID, {}),
                'addClassCleanup': staticmethod(self.addCleanup),
            })
            fixture._textable_fixtures()
            fixture.env.flush_all()
            setup.commit()
            uid = fixture.sender_user.id
            number_id = fixture.number_a.id

            def cursor():
                cr = stack.enter_context(self.registry.cursor())
                cr.execute("SET lock_timeout = '5s'")
                return cr

            def send(cr, key):
                return api.Environment(cr, uid, {})['connect.message'].send(
                    CONTACT, key, outgoing_callerid=SENDER_A, idempotency_key=key)

            def messages(key):
                cr = cursor()
                return api.Environment(cr, SUPERUSER_ID, {})['connect.message'].search([
                    ('textable_number_id', '=', number_id), ('body', '=', key)])

            def echo(cr, key):
                result = api.Environment(cr, SUPERUSER_ID, {})['connect.message']._textable_relay({
                    'MessageID': 'echo-' + key, 'MessageDirection': 'out',
                    'TextableUserID': TEXTABLE_USER_A, 'TextableOrganizationID': ORG_ID,
                    'FromNumber': SENDER_A, 'ToNumber': CONTACT, 'MessageBody': key,
                }, TEXTABLE_USER_A)
                self.assertEqual(result, 'ok')

            # At the exact publication boundary, use a different real caller.
            # Returning from _textable_claim means its owned cursor has committed;
            # the original caller has not reached the transport yet.
            original_claim = type(self.env['connect.message'])._textable_claim
            key = 'publication-' + uuid4().hex
            replay_attempts = []

            def interleave(model, *args, **kwargs):
                result = original_claim(model, *args, **kwargs)
                if result[2]:
                    replay = cursor()
                    with self.assertRaises(UserError):
                        send(replay, key)
                    replay.rollback()
                    replay_attempts.append(True)
                return result

            fake = FakeTextable(200)
            caller = cursor()
            with fake.installed(), patch.object(type(self.env['connect.message']),
                                                '_textable_claim', interleave):
                sent_id = send(caller, key).id
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(messages(key).ids, [])
                caller.commit()
                replay = cursor()
                self.assertEqual(send(replay, key).id, sent_id)
                replay.commit()
            self.assertEqual(replay_attempts, [True])
            self.assertEqual(messages(key).ids, [sent_id])
            self.assertEqual([c.request.method for c in fake.calls], ['POST'])
            self.assertTrue(fake.calls[0].request.url.endswith('/api/send'))

            # Simulated process failure after durable publication, before POST.
            # The caller is rolled back; replay must record unknown without POST.
            key = 'crash-' + uuid4().hex
            class CrashBeforePost(Exception):
                pass
            def crash_after_claim(model, *args, **kwargs):
                result = original_claim(model, *args, **kwargs)
                if result[2]:
                    raise CrashBeforePost()
                return result
            caller = cursor()
            fake = FakeTextable()
            with fake.installed():
                with patch.object(type(self.env['connect.message']), '_textable_claim',
                                  crash_after_claim), self.assertRaises(CrashBeforePost):
                    send(caller, key)
                caller.rollback()
                recovery = cursor()
                send(recovery, key)
                recovery.commit()
            self.assertEqual(fake.calls, [])
            self.assertEqual(len(messages(key)), 1)
            self.assertEqual(messages(key).status, 'unknown')

            for order in ('relay_first', 'caller_first', 'caller_rollback'):
                key = order + '-' + uuid4().hex
                fake = FakeTextable(200)
                caller, relay = cursor(), cursor()
                with fake.installed():
                    send(caller, key)
                    echo(relay, key)
                    if order == 'relay_first':
                        relay.commit()
                        caller.commit()
                    elif order == 'caller_first':
                        caller.commit()
                        relay.commit()
                    else:
                        caller.rollback()  # Actual SQL rollback, never unlink.
                        relay.commit()
                        self.assertFalse(messages(key))
                        recovery = cursor()
                        send(recovery, key)
                        recovery.commit()
                    replay = cursor()
                    send(replay, key)
                    replay.commit()
                rows = messages(key)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows.message_sid, 'echo-' + key)
                self.assertEqual(rows.status, 'sent')
                self.assertEqual([c.request.method for c in fake.calls], ['POST'])
