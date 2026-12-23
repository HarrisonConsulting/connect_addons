"""Prove the SQL fill agrees with the ORM on the most recent rows.

The stored values of a sample are read, the ORM recomputes the same rows, and
any row whose value moved fails the upgrade.
"""
from odoo import SUPERUSER_ID, api

SAMPLE = 1000

CHECKS = (
    ('connect.call', ('company_id', 'average_seconds', 'contact_country',
                      'is_call_attempt', 'handled_call')),
    ('connect.channel', ('company_id',)),
    ('connect.recording', ('company_id',)),
)


def _stored(cr, table, names, ids):
    columns = ', '.join(names)
    cr.execute(f'SELECT id, {columns} FROM {table} WHERE id = ANY(%s) ORDER BY id', [ids])
    return cr.fetchall()


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    for model_name, names in CHECKS:
        model = env[model_name].with_context(active_test=False)
        records = model.search([], order='id desc', limit=SAMPLE)
        if not records:
            continue
        before = _stored(cr, model._table, names, records.ids)
        for name in names:
            env.add_to_compute(model._fields[name], records)
        records.flush_recordset(list(names))
        after = _stored(cr, model._table, names, records.ids)
        moved = [row[0] for row, again in zip(before, after) if row != again]
        assert not moved, '%s: the SQL fill disagrees with the ORM on ids %s' % (
            model_name, moved[:20])
