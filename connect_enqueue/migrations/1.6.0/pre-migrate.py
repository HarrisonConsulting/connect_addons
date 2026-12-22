# -*- coding: utf-8 -*-
"""Pre-migration for connect_enqueue 1.5.0 -> 1.6.0 (Phase 4 — additive).

S1 (Phase 4): the SL attainment "view" no longer requires a managed
``CREATE OR REPLACE VIEW`` at migration time — the model
:class:`connect.sl.attainment` uses Odoo 19's ``_table_query`` property
so the SQL is rendered on each SELECT. Precedent:
``/mnt/odoo/19.0/odoo/addons/sale/report/sale_report.py:241``.

S2: per-queue default SL target seed uses raw SQL (idempotent INSERT
... WHERE NOT EXISTS) so the migration completes even before the
ORM model registry has the new model loaded.

The new tables for Phase 4 (``connect_sl_target``, ``connect_sl_alert``,
``connect_schedule``, ``connect_schedule_period``,
``connect_supervisor_audit``) are created by Odoo's model-init pass
which runs AFTER pre-migrate. The seed below only runs when
``connect_sl_target`` already exists; otherwise it is deferred to the
post-init hook.
"""

import logging

_logger = logging.getLogger(__name__)


def _table_exists(cr, table):
    cr.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name=%s",
        (table,))
    return bool(cr.fetchone())


def _column_exists(cr, table, column):
    cr.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name=%s AND column_name=%s",
        (table, column))
    return bool(cr.fetchone())


def migrate(cr, version):
    if not version:
        return

    targets_seeded = 0

    # S2: idempotent raw-SQL seed. Pre-migrate runs BEFORE the new model
    # registry is loaded, so env['connect.sl.target'].create(...) would
    # fail. Raw INSERT ... WHERE NOT EXISTS handles re-runs and the
    # initial install.
    if (_table_exists(cr, 'connect_queue')
            and _table_exists(cr, 'connect_sl_target')):
        cr.execute("""
            INSERT INTO connect_sl_target (
                queue_id, enabled, target_pct, alert_pct,
                answered_within, unit, task_channel,
                create_uid, write_uid, create_date, write_date)
            SELECT q.id, FALSE, 80.0, 70.0, 20, 'seconds', 'voice',
                   1, 1, NOW(), NOW()
              FROM connect_queue q
             WHERE NOT EXISTS (
                 SELECT 1 FROM connect_sl_target s
                 WHERE s.queue_id = q.id
             )
        """)
        targets_seeded = cr.rowcount or 0
    else:
        _logger.info(
            '[migration:1.6.0] event=migrate '
            'kind=sl_target_table_pending '
            'reason=will_seed_via_post_init')

    # S1: VIEW creation deferred to the model's _table_query — no DDL here.

    _logger.info(
        '[migration:1.6.0] event=migrate_complete '
        'sl_targets_seeded=%s', targets_seeded)
