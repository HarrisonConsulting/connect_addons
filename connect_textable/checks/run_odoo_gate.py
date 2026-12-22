"""Run only on an explicitly supplied disposable Odoo test database.

Does not create databases, read an Odoo config file or configure any provider.
The operator must supply the executable and complete addon paths.
"""
import argparse
import os
import subprocess

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--odoo', required=True)
parser.add_argument('--addons-path', required=True)
parser.add_argument('--socket', required=True)
parser.add_argument('--database', required=True)
parser.add_argument('--db-user', required=True)
parser.add_argument('--mode', choices=['fresh-base', 'transactions'], required=True)
args = parser.parse_args()
if not args.database.startswith('textable_isolated_') or not args.socket.startswith('/'):
    parser.error('Require a disposable textable_isolated_* database and explicit Unix socket directory')
modules = 'connect_textable'
tags = ('textable_transactions' if args.mode == 'transactions' else
        '/connect,/connect_textable')
command = [args.odoo, '-c', '/dev/null', '--addons-path', args.addons_path,
           '--db_host', args.socket, '--db_user', args.db_user, '-d', args.database,
           '--db-filter', '^' + args.database + '$', '--stop-after-init',
           '--without-demo=all', '--test-enable', '--test-tags', tags,
           '-u' if args.mode == 'transactions' else '-i', modules]
env = dict(os.environ, TEXTABLE_TEST_DATABASE=args.database, TEXTABLE_TEST_PGHOST=args.socket)
raise SystemExit(subprocess.call(command, env=env))
