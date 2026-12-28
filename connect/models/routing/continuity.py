# -*- coding: utf-8 -*-
"""Upgrade checks for provider models whose fields are declared on a mixin.

A provider module's pre-migration calls `stash()` with the exact fields that
moved onto a `connect.*.mixin`; its end-migration calls `verify()`. Between
the two, the provider tables lose nothing: the same ir_model_fields rows,
every column, every selection row, a live external id on each of them, and no
fewer rows. Odoo commits after each module it loads, so the two checks run in
different transactions, and a row that a sync or a user adds in between is
allowed; a row count only fails when it went down.

Why the external ids survive: Odoo writes a field's xmlid for the module that
created the model (`module == model._original_module`,
odoo/addons/base/models/ir_model.py:1276), so `connect_twilio` keeps
`connect_twilio.field_connect_twilio_exten__number` even when the field is
declared on `connect.exten.mixin`. A static selection's value xmlids follow
the module that declares the value (odoo/orm/fields_selection.py:179-197,
written by ir_model.py:1620-1626), so they gain a `connect.` xmlid; the old
provider one is then not loaded, and `_process_end` drops only that xmlid
because the record has another (ir_model.py:2710-2718).

The guarantee holds at the end-migration, which Odoo runs before
`_process_end` (odoo/modules/loading.py, STEP 3.5 before STEP 4), so it
covers the state before `_process_end`. A field or selection row with a
loaded xmlid survives `_process_end`, which removes only records left
without one; a provider record whose data no module loads any more can
still be removed there, after the row counts were compared.

Every check raises, so `python -O` cannot strip it.
"""
from odoo.modules.registry import Registry

STASH = 'connect_routing_continuity'


def _require(condition, message, *args):
    """Fail the upgrade with `message % args` unless `condition` holds."""
    if not condition:
        raise AssertionError(message % args)


def _table(model):
    return model.replace('.', '_')


def _columns(cr, table):
    cr.execute("""
        SELECT column_name FROM information_schema.columns
         WHERE table_schema = current_schema() AND table_name = %s
    """, [table])
    return {row[0] for row in cr.fetchall()}


def _count(cr, table):
    cr.execute('SELECT count(*) FROM "%s"' % table)
    return cr.fetchone()[0]


def _field_row(cr, model, name):
    cr.execute("""
        SELECT id, ttype, relation_table FROM ir_model_fields
         WHERE model = %s AND name = %s
    """, [model, name])
    return cr.fetchone()


def _snapshot(cr, moved):
    """Every fact `verify()` compares, as (kind, model, key, value) rows."""
    rows = []
    for model, names in moved.items():
        table = _table(model)
        for column in sorted(_columns(cr, table)):
            rows.append(('column', model, column, 0))
        rows.append(('count', model, table, _count(cr, table)))
        for name in names:
            row = _field_row(cr, model, name)
            _require(row, 'ir_model_fields row missing for %s.%s', model, name)
            field_id, ttype, relation_table = row
            rows.append(('field', model, name, field_id))
            if ttype == 'many2many' and relation_table:
                rows.append(('count', model, relation_table, _count(cr, relation_table)))
            if ttype == 'selection':
                cr.execute("SELECT id, value FROM ir_model_fields_selection WHERE field_id = %s", [field_id])
                for selection_id, value in cr.fetchall():
                    rows.append(('selection', model, '%s:%s' % (name, value), selection_id))
    return rows


def stash(cr, module, moved):
    """Record the state of `moved` ({model: (field, ...)}) before the upgrade."""
    cr.execute("""
        CREATE TABLE IF NOT EXISTS %s (
            module varchar NOT NULL,
            kind varchar NOT NULL,
            model varchar NOT NULL,
            key varchar NOT NULL,
            value bigint NOT NULL
        )
    """ % STASH)
    cr.execute('DELETE FROM %s WHERE module = %%s' % STASH, [module])
    for kind, model, key, value in _snapshot(cr, moved):
        cr.execute(
            'INSERT INTO %s (module, kind, model, key, value) VALUES (%%s, %%s, %%s, %%s, %%s)' % STASH,
            [module, kind, model, key, value])


def verify(cr, module):
    """Fail the upgrade unless every fact `stash()` recorded for `module` still
    holds at the end-migration, before Odoo's `_process_end`."""
    cr.execute('SELECT to_regclass(%s)', [STASH])
    _require(cr.fetchone()[0], '%s missing: the pre-migration of %s did not run', STASH, module)
    cr.execute('SELECT kind, model, key, value FROM %s WHERE module = %%s' % STASH, [module])
    before = cr.fetchall()
    _require(before, 'no stashed state for %s', module)
    loaded = Registry(cr.dbname).loaded_xmlids

    def live_xmlid(res_model, res_id):
        cr.execute("""
            SELECT module || '.' || name FROM ir_model_data
             WHERE model = %s AND res_id = %s
        """, [res_model, res_id])
        return any(xmlid in loaded for (xmlid,) in cr.fetchall())

    for kind, model, key, value in before:
        if kind == 'column':
            _require(key in _columns(cr, _table(model)), 'column %s.%s lost', _table(model), key)
        elif kind == 'count':
            now = _count(cr, key)
            _require(now >= value, 'rows of %s lost: %s -> %s', key, value, now)
        elif kind == 'field':
            row = _field_row(cr, model, key)
            _require(row and row[0] == value, 'ir_model_fields row of %s.%s changed: %s -> %s',
                     model, key, value, row and row[0])
            _require(live_xmlid('ir.model.fields', value), 'no loaded xmlid on field %s.%s', model, key)
        elif kind == 'selection':
            cr.execute('SELECT 1 FROM ir_model_fields_selection WHERE id = %s', [value])
            _require(cr.fetchone(), 'selection row %s of %s lost', key, model)
            _require(live_xmlid('ir.model.fields.selection', value),
                     'no loaded xmlid on selection %s of %s', key, model)
    cr.execute('DELETE FROM %s WHERE module = %%s' % STASH, [module])
    cr.execute('SELECT count(*) FROM %s' % STASH)
    if not cr.fetchone()[0]:
        cr.execute('DROP TABLE %s' % STASH)
