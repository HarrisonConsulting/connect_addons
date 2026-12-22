"""Explicit isolated-PostgreSQL gate; never connects during normal discovery.

Run with: python test_claim_publication_pg.py --database <isolated_db> --socket <postgres_socket_dir>
Both parameters are mandatory. Uses Unix-socket peer authentication; no DSN or secrets. This proves the
lock publication ordering with actual cursors, not the Odoo send integration.
"""
import sys
import unittest
from uuid import uuid4

DATABASE = None
SOCKET = None
if '--database' in sys.argv:
    index = sys.argv.index('--database')
    DATABASE = sys.argv[index + 1]
    del sys.argv[index:index + 2]


if '--socket' in sys.argv:
    index = sys.argv.index('--socket')
    SOCKET = sys.argv[index + 1]
    del sys.argv[index:index + 2]


if DATABASE and (not DATABASE.startswith('textable_isolated_') or not SOCKET or not SOCKET.startswith('/')):
    raise SystemExit('Require explicit disposable textable_isolated_* database and Unix socket directory')


@unittest.skipUnless(DATABASE and SOCKET, 'requires explicit isolated PostgreSQL database')
class ClaimPublicationPG(unittest.TestCase):
    def test_forced_replay_between_publication_and_post(self):
        import ast
        from pathlib import Path
        import psycopg2
        source = Path(__file__).parents[1] / 'models/message.py'
        helper = next(node for node in ast.parse(source.read_text()).body
                      if isinstance(node, ast.FunctionDef) and node.name == '_lock_caller_intent')
        namespace = dict(INTENT_LOCK_CLASS=0x54584249, UserError=RuntimeError)
        exec(compile(ast.Module(body=[helper], type_ignores=[]), str(source), 'exec'), namespace)
        lock_caller = namespace['_lock_caller_intent']
        table = 'textable_test_' + uuid4().hex
        caller, owner, replay = [psycopg2.connect(dbname=DATABASE, host=SOCKET)
                                 for _ in range(3)]
        try:
            with owner.cursor() as cr:
                cr.execute('CREATE TABLE ' + table + ' (id int PRIMARY KEY, kind text)')
            owner.commit()
            with owner.cursor() as cr:
                cr.execute('INSERT INTO ' + table + " VALUES (1, 'intent')")
            # Actual repaired ordering: caller locks an uncommitted intent id,
            # then owner publishes. Force replay before caller performs POST.
            with caller.cursor() as cr:
                lock_caller(cr, 1)
            owner.commit()
            with replay.cursor() as cr:
                cr.execute('SELECT kind FROM ' + table + ' WHERE id=1')
                self.assertEqual(cr.fetchone(), ('intent',))
                cr.execute('SELECT pg_try_advisory_xact_lock(1415070281, 1)')
                self.assertFalse(cr.fetchone()[0])
            with caller.cursor() as cr:
                cr.execute('INSERT INTO ' + table + " VALUES (2, 'message')")
            caller.commit()
            replay.rollback()
            with replay.cursor() as cr:
                cr.execute('SELECT pg_try_advisory_xact_lock(1415070281, 1)')
                self.assertTrue(cr.fetchone()[0])
                cr.execute('SELECT count(*) FROM ' + table + " WHERE kind='message'")
                self.assertEqual(cr.fetchone()[0], 1)
        finally:
            caller.rollback()
            replay.rollback()
            owner.rollback()
            with owner.cursor() as cr:
                cr.execute('DROP TABLE IF EXISTS ' + table)
            owner.commit()
            for connection in (caller, owner, replay):
                connection.close()


if __name__ == '__main__':
    unittest.main()
