# -*- coding: utf-8 -*-
"""Pre-migration for connect_enqueue 1.4.0 -> 1.5.0 (Phase 3 — additive).

Per PRD §5.1:

1. Create one default `connect.workflow` per existing `connect.queue`
   named `<queue.name> Default Workflow`. aging_enabled=True with the
   PRD-spec defaults so I5 starvation prevention is on by default.
2. Assign each queue's `workflow_id` to its newly-created default
   workflow. Idempotent: queues that already have a workflow_id
   (re-run) are skipped.
3. Backfill `effective_priority = priority` (zero by default) on every
   existing `connect.task`. Idempotent: targets only rows where
   effective_priority IS NULL. (S13: zero is a legitimate value
   post-Phase-3; do NOT overwrite zero rows.)

The `Global Defaults` workflow is seeded by data/default_workflows.xml
on the post-load pass; this pre-migrate runs BEFORE the data load,
so we don't seed the global one here.

Phase 3 is purely additive on the data model — no destructive
post-migrate is needed. Rollback = downgrade module.
"""

import logging

from odoo import SUPERUSER_ID, api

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

    env = api.Environment(cr, SUPERUSER_ID, {})

    # The Phase 3 model tables don't exist yet at pre-migrate time
    # (Odoo creates them on the model-init pass that runs AFTER
    # pre-migrate). But the new columns on connect_task / connect_queue
    # are also created by the model-init pass — so backfill must defer
    # to post-migrate OR run via raw SQL once columns are confirmed
    # present.
    #
    # We run the seed workflow + assignment ON the post-init side for
    # safety (data XML can't run programmatic per-queue iteration). To
    # keep this pre-migrate file useful, we ensure the column we'll
    # write to exists via _auto_init's column-creation path — Odoo's
    # base/init.py invokes _auto_init AFTER pre-migrate but BEFORE
    # data files load.
    #
    # The actual seeding happens in post_init_hook (called by Odoo
    # AFTER both pre-migrate and data load), or we can also run it
    # here defensively if columns already exist on a re-run.

    queues_seeded = 0
    tasks_backfilled = 0

    if not _table_exists(cr, 'connect_queue'):
        _logger.info(
            '[migration:1.5.0] event=migrate kind=no_queue_table; nothing '
            'to seed.')
        return

    if not _column_exists(cr, 'connect_queue', 'workflow_id'):
        _logger.info(
            '[migration:1.5.0] event=migrate kind=column_pending '
            'reason=workflow_id_not_yet_present; will seed via '
            'post_init_hook.')
    else:
        # Pre-flight: count queues without a workflow.
        cr.execute(
            "SELECT id, name FROM connect_queue WHERE workflow_id IS NULL")
        queues_to_seed = cr.fetchall()
        if not queues_to_seed:
            _logger.info(
                '[migration:1.5.0] event=migrate kind=idempotent_skip '
                'reason=all_queues_have_workflow')
        else:
            # S16: share the seed helper with the post_init_hook.
            try:
                from odoo.addons.connect_enqueue.models.workflow import (
                    seed_default_workflow_for_queue)
            except Exception:
                seed_default_workflow_for_queue = None
            Queue = env['connect.queue'].sudo()
            for q_id, q_name in queues_to_seed:
                try:
                    queue_rec = Queue.browse(q_id)
                    if seed_default_workflow_for_queue is not None:
                        wf = seed_default_workflow_for_queue(env, queue_rec)
                    else:
                        # Fallback if helper import failed for any reason.
                        Workflow = env['connect.workflow'].sudo()
                        wf = Workflow.create({
                            'name': f'{q_name} Default Workflow',
                            'is_global': False,
                            'aging_enabled': True,
                            'aging_period_seconds': 60,
                            'aging_step': 1,
                            'aging_max_boost': 1000,
                            'active': True,
                        })
                        queue_rec.write({'workflow_id': wf.id})
                    queues_seeded += 1
                    _logger.info(
                        '[migration:1.5.0] event=migrate '
                        'kind=workflow_seeded queue_id=%s workflow_id=%s',
                        q_id, wf.id)
                except Exception:
                    _logger.exception(
                        '[migration:1.5.0] event=migrate_anomaly '
                        'kind=workflow_seed_failed queue_id=%s', q_id)

    # Backfill effective_priority on existing tasks.
    # S13: drop the `OR effective_priority = 0` clause. Zero is a
    # legitimate post-Phase-3 value (workflow recomputed and the task
    # genuinely settled at zero); only NULL rows need backfilling.
    if not _column_exists(cr, 'connect_task', 'effective_priority'):
        _logger.info(
            '[migration:1.5.0] event=migrate kind=column_pending '
            'reason=effective_priority_not_yet_present')
    else:
        try:
            cr.execute("""
                UPDATE connect_task
                SET effective_priority = COALESCE(priority, 0)
                WHERE effective_priority IS NULL
            """)
            tasks_backfilled = cr.rowcount
            _logger.info(
                '[migration:1.5.0] event=migrate '
                'kind=backfill_effective_priority rows_updated=%s',
                tasks_backfilled)
        except Exception:
            _logger.exception(
                '[migration:1.5.0] event=migrate_anomaly '
                'kind=effective_priority_backfill_failed')

    # S14: rollup summary so a single grep returns the migration state.
    _logger.info(
        '[migration:1.5.0] event=migrate_complete '
        'queues_seeded=%s tasks_backfilled=%s',
        queues_seeded, tasks_backfilled)
