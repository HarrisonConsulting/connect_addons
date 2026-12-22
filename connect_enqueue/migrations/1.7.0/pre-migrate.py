# -*- coding: utf-8 -*-
"""Pre-migration for connect_enqueue 1.6.0 -> 1.7.0 (Phase 5 — multi-channel).

The single schema change is the EXCLUDE constraint swap on
connect_task_reservation:

    OLD (Phase 2): _one_open_per_agent on (agent_id WITH =)
                   WHERE state IN ('offered', 'accepted')
    NEW (Phase 5): _one_open_per_agent_channel on
                   (agent_id WITH =, channel WITH =)
                   WHERE state IN ('offered', 'accepted')

Migration safety (PRD §11.1):
- ASSERT zero in-flight reservations before swapping (offered/accepted).
  In production the reservation reconciler closes stale offers within
  seconds; this assert provides defense-in-depth so the swap can't fail
  mid-execution.
- DROP CONSTRAINT IF EXISTS / CREATE if NOT EXISTS — fully idempotent.
- The `channel` column is added by Odoo's _auto_init pass that runs
  AFTER pre-migrate (it's a related/store field on the model). We
  defer the constraint creation to post-init via a regular model
  Constraint declaration; this script handles the DROP only.

Existing voice reservations (channel='voice' implicitly) are preserved
through the migration. The new EXCLUDE allows them as long as no
agent has two open `voice` reservations simultaneously, which is
already enforced by the OLD constraint pre-swap.

Precedent for raw-SQL constraint swap inside pre-migrate:
  connect_enqueue/migrations/1.4.0/pre-migrate.py — entered_at trigger reinstall
  pattern for connect_task.
"""

import logging

from odoo import SUPERUSER_ID, api
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


def _table_exists(cr, table):
    cr.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name=%s",
        (table,))
    return bool(cr.fetchone())


def _constraint_exists(cr, table, constraint):
    cr.execute(
        "SELECT 1 FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid "
        "WHERE t.relname = %s AND c.conname = %s",
        (table, constraint))
    return bool(cr.fetchone())


def migrate(cr, version):
    if not version:
        return
    if not _table_exists(cr, 'connect_task_reservation'):
        _logger.info(
            '[migration:1.7.0] event=migrate kind=skip '
            'reason=no_reservation_table')
        return

    # 1. ASSERT zero in-flight reservations before the swap (PRD §11.1).
    #    If any are open, ABORT — silently revoking voice offers mid-
    #    migration would drop live customer calls. The operator's
    #    recovery path is to drain the queue (let the reservation
    #    reconciler timeout outstanding offers — typically <60s) and
    #    re-run the migration.
    cr.execute(
        "SELECT id FROM connect_task_reservation "
        "WHERE state IN ('offered', 'accepted') "
        "ORDER BY id LIMIT 50")
    rows = cr.fetchall()
    open_count = len(rows)
    if open_count:
        ids_list = [r[0] for r in rows]
        _logger.warning(
            '[migration:1.7.0] event=migrate '
            'kind=open_reservations_present count=%s ids=%s '
            'action=abort_migration', open_count, ids_list)
        raise UserError(api.Environment(cr, SUPERUSER_ID, {})._(
            "Phase 5 migration cannot proceed: %(n)d in-flight "
            "reservation(s) exist. Drain the queue (let the reservation "
            "reconciler timeout existing offers; typically <60s) before "
            "upgrading. Affected reservation IDs (first 50): %(ids)s",
            n=open_count, ids=ids_list))

    # 2. Drop the Phase 2 EXCLUDE constraint.
    #    Odoo's auto-generated constraint name is the model field name;
    #    Phase 2 used `connect_task_reservation__one_open_per_agent`.
    #    Search by pattern so we catch any naming variation.
    cr.execute(
        "SELECT c.conname FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid "
        "WHERE t.relname = 'connect_task_reservation' "
        "  AND c.contype = 'x' "  # 'x' = EXCLUSION
        "  AND pg_get_constraintdef(c.oid) LIKE '%agent_id WITH =%'"
    )
    rows = cr.fetchall()
    dropped = 0
    for (conname,) in rows:
        # Skip if it already includes channel — that's the new constraint
        # being re-applied via re-migrate. Idempotent.
        cr.execute(
            "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
            "WHERE c.conname = %s", (conname,))
        cdef = (cr.fetchone() or [''])[0] or ''
        if 'channel WITH' in cdef:
            continue
        try:
            cr.execute(
                f'ALTER TABLE connect_task_reservation '
                f'DROP CONSTRAINT IF EXISTS "{conname}"')
            dropped += 1
        except Exception:
            _logger.exception(
                '[migration:1.7.0] event=migrate '
                'kind=drop_constraint_failed conname=%s', conname)

    # 3. The new EXCLUDE constraint is declared via models.Constraint on
    #    the Python model — Odoo's auto_init creates it AFTER pre-migrate
    #    runs. We do not create it here because the `channel` column
    #    needs to be added first (also via auto_init).

    _logger.info(
        '[migration:1.7.0] event=migrate_complete '
        'old_constraints_dropped=%s open_reservations_at_start=%s',
        dropped, open_count)
