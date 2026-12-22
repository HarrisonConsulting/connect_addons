# -*- coding: utf-8 -*-
"""Module-level install/uninstall hooks for connect_enqueue.

The entered_at immutability invariant is enforced by a PostgreSQL
BEFORE UPDATE trigger installed in QueueEntry._auto_init() (see
models/queue_entry.py). Odoo's table-level cleanup on uninstall removes
the trigger when the table is dropped, but the plpgsql function persists
in the schema unless we drop it explicitly. This hook closes that gap.
"""

import logging

logger = logging.getLogger(__name__)


def uninstall_hook(env):
    """Drop the entered_at immutability triggers and their plpgsql functions.

    Idempotent: uses IF EXISTS for all drops so a partial uninstall
    (table already removed by a prior run) doesn't error.

    Migrations drop the connect_queue_entry table and its trigger
    function; only the connect_task trigger needs handling here.
    """
    # connect_task trigger.
    try:
        env.cr.execute(
            'DROP TRIGGER IF EXISTS connect_task_entered_at_trigger '
            'ON connect_task'
        )
    except Exception as e:
        logger.warning('Failed to drop task entered_at trigger: %s', e)
    try:
        env.cr.execute(
            'DROP FUNCTION IF EXISTS connect_task_entered_at_immutable()'
        )
    except Exception as e:
        logger.warning('Failed to drop task entered_at function: %s', e)

    # No physical SQL view to drop — the SL attainment model uses Odoo 19's
    # ``_table_query`` property. Defensive DROP retained for DBs upgraded
    # from older builds that may have left the view behind.
    try:
        env.cr.execute('DROP VIEW IF EXISTS connect_sl_attainment_v')
    except Exception as e:
        logger.warning(
            'Failed to drop legacy connect_sl_attainment_v view: %s', e)

    logger.info('connect_enqueue uninstall_hook: triggers + functions removed')
