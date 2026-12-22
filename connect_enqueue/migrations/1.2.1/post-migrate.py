# -*- coding: utf-8 -*-
"""Post-migration for connect_enqueue 1.2.0 -> 1.2.1.

Best-effort backfill of abandoned_at from ended_at on historical
abandoned entries. Reserved for Phase 2 reporting; populating here
gives the reservation dispatcher a richer dataset to reason about.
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
    if not _column_exists(cr, 'connect_queue_entry', 'abandoned_at'):
        logger.info('post-migrate: abandoned_at backfill skipped (column not yet present)')
        return
    cr.execute("""
        UPDATE connect_queue_entry
           SET abandoned_at = ended_at
         WHERE status = 'abandoned'
           AND abandoned_at IS NULL
           AND ended_at IS NOT NULL
    """)
    logger.info('post-migrate: abandoned_at backfilled from ended_at (%s rows)',
                cr.rowcount)
