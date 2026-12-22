from . import controllers
from . import models

from .models.hooks import uninstall_hook  # noqa: F401 — exported for manifest

import logging
from odoo import api, SUPERUSER_ID

_logger = logging.getLogger(__name__)
def post_init_hook(*args):
    """
    Hook called after module installation.

    Compatible with both Odoo 15 (cr, registry) and Odoo 16+ (env) signatures.
    """
    # Seed a default workflow per existing queue and backfill
    # effective_priority. Idempotent: skips queues that already have a
    # workflow_id; only backfills tasks where effective_priority IS NULL
    # (zero is a legitimate value post-install).
    try:
        if len(args) == 1:
            env = args[0]
        else:
            cr, registry = args
            env = api.Environment(cr, SUPERUSER_ID, {})
        from .models.workflow import seed_default_workflow_for_queue
        Queue = env['connect.queue'].sudo()
        seeded = 0
        for q in Queue.search([('workflow_id', '=', False)]):
            try:
                seed_default_workflow_for_queue(env, q)
                seeded += 1
            except Exception:
                _logger.exception(
                    '[phase3] event=workflow_seed_failed queue_id=%s',
                    q.id)
        if seeded:
            _logger.info(
                '[phase3] event=workflow_seeded count=%s', seeded)
        # Backfill effective_priority for any pre-existing tasks.
        try:
            env.cr.execute("""
                UPDATE connect_task
                SET effective_priority = COALESCE(priority, 0)
                WHERE effective_priority IS NULL
            """)
            if env.cr.rowcount:
                _logger.info(
                    '[phase3] event=effective_priority_backfilled count=%s',
                    env.cr.rowcount)
        except Exception:
            _logger.exception(
                '[phase3] event=effective_priority_backfill_failed')
    except Exception:
        _logger.exception('[phase3] event=post_init_phase3_failed')

    # Seed one disabled SL target per queue. On a fresh install the
    # migrations/ folder is NOT invoked; this hook is the single source of
    # truth for first-time SL target seeding.
    # The SL attainment view is driven by ``_table_query`` on
    # ``connect.sl.attainment`` — no DDL to manage on install.
    # Precedent: /mnt/odoo/19.0/odoo/addons/sale/report/sale_report.py:241
    try:
        if len(args) == 1:
            env = args[0]
        else:
            cr, registry = args
            env = api.Environment(cr, SUPERUSER_ID, {})
        try:
            Target = env['connect.sl.target'].sudo()
            seeded = 0
            for q in env['connect.queue'].sudo().search([]):
                if not q.sl_target_ids:
                    Target.create({
                        'queue_id': q.id,
                        'enabled': False,
                        'target_pct': 80.0,
                        'alert_pct': 70.0,
                        'answered_within': 20,
                        'unit': 'seconds',
                        'task_channel': 'voice',
                    })
                    seeded += 1
            if seeded:
                _logger.info(
                    '[phase4] event=sl_targets_seeded count=%s', seeded)
        except Exception:
            _logger.exception('[phase4] event=sl_target_seed_failed')
    except Exception:
        _logger.exception('[phase4] event=post_init_phase4_failed')

    # Seed per-channel SL target templates per queue (all disabled).
    # One row per (queue, channel) when none exists; admin enables per
    # channel as the deployment activates each channel.
    try:
        if len(args) == 1:
            env = args[0]
        else:
            cr, registry = args
            env = api.Environment(cr, SUPERUSER_ID, {})
        Target = env['connect.sl.target'].sudo()
        channel_defaults = [
            ('chat', 60, 'seconds', 80.0, 70.0),
            ('sms', 5, 'minutes', 80.0, 70.0),
            ('email', 4, 'hours', 90.0, 80.0),
        ]
        seeded5 = 0
        for q in env['connect.queue'].sudo().search([]):
            existing_channels = set(q.sl_target_ids.mapped('task_channel'))
            for chan, within, unit, target_pct, alert_pct in channel_defaults:
                if chan in existing_channels:
                    continue
                Target.create({
                    'queue_id': q.id,
                    'enabled': False,
                    'target_pct': target_pct,
                    'alert_pct': alert_pct,
                    'answered_within': within,
                    'unit': unit,
                    'task_channel': chan,
                })
                seeded5 += 1
        if seeded5:
            _logger.info(
                '[phase5] event=sl_targets_seeded count=%s', seeded5)
    except Exception:
        _logger.exception('[phase5] event=post_init_phase5_failed')
