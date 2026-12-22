# -*- coding: utf-8 -*-
"""Pre-migration for connect_enqueue 1.2.0 -> 1.2.1.

Backfills queue defaults for new fields. The DB trigger that enforces
entered_at immutability is installed by QueueEntry._auto_init() during
the regular module load — NOT here — because _auto_init runs after
this script.
"""

import logging

logger = logging.getLogger(__name__)


def _column_exists(cr, table, col):
    cr.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = %s AND column_name = %s",
        (table, col),
    )
    return bool(cr.fetchone())


def migrate(cr, version):
    if not version:
        return
    # Backfill queue defaults via raw SQL (faster than ORM for a
    # potentially large table; the new columns may not be in the ORM
    # cache yet at this stage of the migration).
    #
    # IMPORTANT: use existence checks rather than try/except for SQL errors.
    # A failed SQL statement aborts the entire PostgreSQL transaction, so any
    # subsequent query on the same cursor will fail with "current transaction
    # is aborted" — even if Python caught the exception.
    if _column_exists(cr, 'connect_queue', 'callback_pin_ttl_minutes'):
        cr.execute("""
            ALTER TABLE connect_queue
            ALTER COLUMN callback_pin_ttl_minutes SET DEFAULT 60
        """)
    else:
        logger.info('pre-migrate: callback_pin_ttl_minutes default not set (column not yet present)')

    # Best-effort backfill for any rows already created against 1.2.0.
    for col, default in (
        ('callback_pin_ttl_minutes', 60),
        ('retry_callback_max_attempts', 3),
        ('short_abandon_seconds', 5),
    ):
        if _column_exists(cr, 'connect_queue', col):
            cr.execute(
                f'UPDATE connect_queue SET {col} = %s WHERE {col} IS NULL',
                (default,),
            )
        else:
            logger.info('pre-migrate: backfill %s skipped (column not yet present)', col)

    if _column_exists(cr, 'connect_queue', 'task_channel'):
        cr.execute(
            "UPDATE connect_queue SET task_channel = 'voice' WHERE task_channel IS NULL"
        )
    else:
        logger.info('pre-migrate: task_channel backfill skipped (column not yet present)')
