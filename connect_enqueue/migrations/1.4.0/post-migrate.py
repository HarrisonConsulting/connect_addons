# -*- coding: utf-8 -*-
"""Post-migration for connect_enqueue 1.3.0 -> 1.4.0 (Phase C — destructive).

Drops the legacy connect_queue_entry + connect_queue_agent tables and the
presence_status / dnd_enabled columns on connect_user. Gated on
ir.config_parameter `connect_enqueue.migration_ack_1_4_0` matching today's
date in YYYYMMDD form.

Pre-flight checks:
  - connect_task row count >= connect_queue_entry row count
  - ack key matches today

If either fails, the script logs a clear warning and exits without
destructive changes — re-runnable on a subsequent day after the operator
sets the ack.
"""

import logging
from datetime import datetime, timezone

from odoo import SUPERUSER_ID, api
from odoo.exceptions import UserError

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


def _verify_task_count(cr):
    """Refuse destructive cleanup unless connect_task holds at least as
    many rows as legacy connect_queue_entry."""
    if not _table_exists(cr, 'connect_queue_entry'):
        return True
    cr.execute('SELECT COUNT(*) FROM connect_queue_entry')
    legacy = cr.fetchone()[0]
    cr.execute('SELECT COUNT(*) FROM connect_task')
    new = cr.fetchone()[0]
    if new < legacy:
        _logger.error(
            '[migration:1.4.0] event=migrate_anomaly kind=row_count_mismatch '
            'connect_task=%s connect_queue_entry=%s', new, legacy)
        return False
    return True


def migrate(cr, version):
    if not version:
        return

    env = api.Environment(cr, SUPERUSER_ID, {})

    today = datetime.now(timezone.utc).strftime('%Y%m%d')
    ack = (env['ir.config_parameter'].sudo()
           .get_param('connect_enqueue.migration_ack_1_4_0', '') or '').strip()

    if ack != today:
        # B8 (1.7.1): stricter ack-gate. The first stale-ack attempt logs
        # a WARNING and persists a flag. The SECOND attempt with a stale
        # ack raises UserError so the operator notices instead of
        # silently skipping the destructive cleanup forever.
        skipped_at_key = 'connect_enqueue.migration_1_4_0_skipped_at'
        skipped_at = (env['ir.config_parameter'].sudo()
                      .get_param(skipped_at_key, '') or '').strip()
        if skipped_at:
            _logger.error(
                '[migration:1.4.0] event=migrate kind=ack_stale_repeat '
                'today=%s ack=%r prior_skip=%s',
                today, ack, skipped_at)
            raise UserError(
                'connect_enqueue 1.4.0 destructive cleanup skipped on a '
                f'previous run ({skipped_at}). The operator-ack key '
                '`connect_enqueue.migration_ack_1_4_0` is still stale '
                f'(value={ack!r}, expected today={today}). Update the '
                'ack to today or clear '
                f'`{skipped_at_key}` after reviewing the dry-run report '
                'before retrying.')
        env['ir.config_parameter'].sudo().set_param(
            skipped_at_key,
            datetime.now(timezone.utc).isoformat())
        _logger.warning(
            '[migration:1.4.0] event=migrate kind=ack_missing today=%s ack=%r '
            'destructive cleanup SKIPPED. Set ir.config_parameter '
            '`connect_enqueue.migration_ack_1_4_0=%s` to authorize dropping '
            'legacy connect_queue_entry + connect_queue_agent + '
            'connect_user.presence_status / dnd_enabled. A repeat skip '
            'on a later upgrade will raise UserError.',
            today, ack, today)
        return

    if not _verify_task_count(cr):
        _logger.error(
            '[migration:1.4.0] event=migrate kind=verification_failed '
            'aborting destructive cleanup; run pre-migrate again.')
        return

    # ------------------------------------------------------------------
    # 1. Drop connect_queue_entry table — connect.task is the new source.
    # ------------------------------------------------------------------
    if _table_exists(cr, 'connect_queue_entry'):
        try:
            cr.execute('DROP TABLE IF EXISTS connect_queue_entry CASCADE')
            _logger.info(
                '[migration:1.4.0] event=migrate kind=drop_table '
                'table=connect_queue_entry')
        except Exception:
            _logger.exception(
                '[migration:1.4.0] event=migrate_anomaly '
                'kind=drop_failed table=connect_queue_entry')

    # ------------------------------------------------------------------
    # 2. Drop connect_queue_agent legacy table (already drained Phase 1).
    # ------------------------------------------------------------------
    if _table_exists(cr, 'connect_queue_agent'):
        try:
            cr.execute('DROP TABLE IF EXISTS connect_queue_agent CASCADE')
            _logger.info(
                '[migration:1.4.0] event=migrate kind=drop_table '
                'table=connect_queue_agent')
        except Exception:
            _logger.exception(
                '[migration:1.4.0] event=migrate_anomaly '
                'kind=drop_failed table=connect_queue_agent')

    # ------------------------------------------------------------------
    # 3. Drop stored presence columns on connect_user; models/connect_user.py
    #    provides them as activity-derived computes when connect_enqueue loads.
    # ------------------------------------------------------------------
    for col in ('presence_status', 'dnd_enabled'):
        if _column_exists(cr, 'connect_user', col):
            try:
                cr.execute(
                    'ALTER TABLE connect_user DROP COLUMN IF EXISTS %s' % col)
                _logger.info(
                    '[migration:1.4.0] event=migrate kind=drop_column '
                    'table=connect_user column=%s', col)
            except Exception:
                _logger.exception(
                    '[migration:1.4.0] event=migrate_anomaly '
                    'kind=drop_column_failed table=connect_user column=%s',
                    col)

    # ------------------------------------------------------------------
    # 4. Drop the entered_at trigger / function for connect_queue_entry.
    #    The connect_task variant remains.
    # ------------------------------------------------------------------
    try:
        cr.execute(
            'DROP TRIGGER IF EXISTS connect_queue_entry_entered_at_trigger '
            'ON connect_queue_entry')
    except Exception:
        # Table may already be gone; ignore.
        pass
    try:
        cr.execute(
            'DROP FUNCTION IF EXISTS connect_queue_entry_entered_at_immutable()')
    except Exception:
        pass

    # B8 (1.7.1): clear the prior-skip flag now that the destructive
    # cleanup has run successfully.
    try:
        env['ir.config_parameter'].sudo().set_param(
            'connect_enqueue.migration_1_4_0_skipped_at', '')
    except Exception:
        pass

    _logger.info(
        '[migration:1.4.0] event=migrate kind=destructive_cleanup_complete '
        'ack=%s', today)
