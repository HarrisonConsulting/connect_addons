"""Prove the hand-over to connect_pbx_twilio kept every column and row.

Compares the tables the moved fields live in with the snapshot the
pre-migration took, then removes the snapshot.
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
    changed = {t: (before[t], after.get(t)) for t in before if after.get(t) != before[t]}
    if changed:
        raise AssertionError('Rows changed in the hand-over: %s' % changed)

    cr.execute("SELECT state FROM ir_module_module WHERE name = %s", (pre.BRIDGE,))
    state = cr.fetchone()[0]
    cr.execute("DELETE FROM ir_config_parameter WHERE key = %s", (pre.COUNTS_KEY,))
    _logger.info(
        'connect_pbx 19.0.2.1.0: %s tables unchanged after the hand-over (%s); %s is %s',
        len(after), ', '.join('%s=%s' % (t, after[t][0]) for t in sorted(after)),
        pre.BRIDGE, state)
