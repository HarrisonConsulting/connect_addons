"""Prove the hand-over to connect_pbx_twilio lost no column, row or value.

Compares the tables the moved fields live in with the snapshot the
pre-migration took, then removes the snapshot. Odoo commits after each module
it loads, so the two snapshots are taken in different transactions; the
comparison only fails on a number that went down (see pre-migration
`snapshot`).
"""

import importlib.util
import json
import logging
import os

_logger = logging.getLogger(__name__)


def _pre():
    path = os.path.join(os.path.dirname(__file__), 'pre-migration.py')
    spec = importlib.util.spec_from_file_location('connect_pbx_pre_19_0_2_1_0', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def migrate(cr, version):
    if not version:
        return
    pre = _pre()
    cr.execute("SELECT value FROM ir_config_parameter WHERE key = %s", (pre.COUNTS_KEY,))
    row = cr.fetchone()
    if not row:
        raise AssertionError('The connect_pbx 19.0.2.1.0 pre-migration left no snapshot.')
    before = json.loads(row[0])

    missing = []
    for table, columns in pre.MOVED_COLUMNS.items():
        if table not in before:
            continue
        cr.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s",
            (table,))
        present = {name for (name,) in cr.fetchall()}
        missing.extend('%s.%s' % (table, c) for c in columns if c not in present)
    if missing:
        raise AssertionError('Columns lost in the hand-over: %s' % ', '.join(missing))

    after = pre.snapshot(cr)
    lost = {
        '%s.%s' % (table, key): (count, after.get(table, {}).get(key, 0))
        for table, counts in before.items()
        for key, count in counts.items()
        if after.get(table, {}).get(key, 0) < count
    }
    if lost:
        raise AssertionError('Rows or values lost in the hand-over (before, after): %s' % lost)

    cr.execute("SELECT state FROM ir_module_module WHERE name = %s", (pre.BRIDGE,))
    state = cr.fetchone()[0]
    cr.execute("DELETE FROM ir_config_parameter WHERE key = %s", (pre.COUNTS_KEY,))
    _logger.info(
        'connect_pbx 19.0.2.1.0: %s tables kept every row and value in the hand-over (%s); %s is %s',
        len(after), ', '.join('%s=%s' % (t, after[t]['rows']) for t in sorted(after)),
        pre.BRIDGE, state)
