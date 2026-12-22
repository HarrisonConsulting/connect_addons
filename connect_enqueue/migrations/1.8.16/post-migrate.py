# -*- coding: utf-8 -*-
"""1.8.16 post-migrate — generic work binding cutover.

Wave 1 renames ``connect.email.thread.link`` to ``connect.work.binding``
and generalizes the record pointer away from email-specific naming. Keep
the underlying table and historical rows intact:

1. Backfill the new ``binding_type`` column.
2. Migrate any lingering ``mail_thread_*`` columns to ``source_*`` when
   the ORM field rename did not already do so.
3. Repoint dependent metadata to the new model without stranding
   saved filters or old xmlids.

The migration is idempotent and safe across partial upgrades.
"""

import logging

_logger = logging.getLogger(__name__)


def _column_exists(cr, table, column):
    cr.execute("""
        SELECT 1
          FROM information_schema.columns
         WHERE table_name = %s
           AND column_name = %s
    """, (table, column))
    return bool(cr.fetchone())


def _column_type(cr, table, column):
    cr.execute("""
        SELECT data_type
          FROM information_schema.columns
         WHERE table_name = %s
           AND column_name = %s
    """, (table, column))
    row = cr.fetchone()
    return row[0] if row else None


def migrate(cr, version):
    if not version:
        return

    table = 'connect_email_thread_link'
    cr.execute("""
        SELECT 1
          FROM information_schema.tables
         WHERE table_name = %s
    """, (table,))
    if not cr.fetchone():
        _logger.info(
            '[migration:1.8.16] event=work_binding_table_missing')
        return

    renames = (
        ('mail_thread_ref', 'source_ref'),
        ('mail_thread_model', 'source_model'),
        ('mail_thread_res_id', 'source_res_id'),
    )
    for old, new in renames:
        old_exists = _column_exists(cr, table, old)
        new_exists = _column_exists(cr, table, new)
        if old_exists and not new_exists:
            cr.execute(
                'ALTER TABLE connect_email_thread_link '
                'RENAME COLUMN "%s" TO "%s"' % (old, new))
            _logger.info(
                '[migration:1.8.16] event=column_renamed old=%s new=%s',
                old, new)
            continue
        if old_exists and new_exists:
            cr.execute(
                'UPDATE connect_email_thread_link '
                'SET "%s" = "%s" '
                'WHERE "%s" IS NULL AND "%s" IS NOT NULL' % (
                    new, old, new, old))
            cr.execute(
                'ALTER TABLE connect_email_thread_link '
                'DROP COLUMN "%s"' % old)
            _logger.info(
                '[migration:1.8.16] event=column_merged old=%s new=%s',
                old, new)

    if _column_exists(cr, table, 'binding_type'):
        cr.execute("""
            UPDATE connect_email_thread_link
               SET binding_type = 'odoo_record'
             WHERE binding_type IS NULL
        """)

    cr.execute(
        "SELECT id FROM ir_model WHERE model = %s",
        ('connect.work.binding',))
    new_model = cr.fetchone()
    cr.execute(
        "SELECT id FROM ir_model WHERE model = %s",
        ('connect.email.thread.link',))
    old_model = cr.fetchone()
    if old_model and new_model:
        cr.execute("""
            UPDATE ir_model_access
               SET model_id = %s
             WHERE model_id = %s
        """, (new_model[0], old_model[0]))
        cr.execute("""
            UPDATE ir_rule
               SET model_id = %s
             WHERE model_id = %s
        """, (new_model[0], old_model[0]))
        if _column_exists(cr, 'ir_filters', 'model_id'):
            if _column_type(cr, 'ir_filters', 'model_id') in (
                    'integer', 'bigint', 'smallint'):
                cr.execute("""
                    UPDATE ir_filters
                       SET model_id = %s
                     WHERE model_id = %s
                """, (new_model[0], old_model[0]))
            else:
                cr.execute("""
                    UPDATE ir_filters
                       SET model_id = %s
                     WHERE model_id = %s
                """, ('connect.work.binding', 'connect.email.thread.link'))
        cr.execute("""
            UPDATE ir_model_data
               SET res_id = %s
             WHERE module = %s
               AND name = %s
        """, (new_model[0], 'connect_enqueue',
              'model_connect_email_thread_link'))
    if old_model:
        cr.execute("""
            DELETE FROM ir_model
             WHERE id = %s
               AND model = %s
        """, (old_model[0], 'connect.email.thread.link'))

    _logger.info('[migration:1.8.16] event=work_binding_cutover_complete')
