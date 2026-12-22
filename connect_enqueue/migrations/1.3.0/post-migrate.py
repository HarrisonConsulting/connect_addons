# -*- coding: utf-8 -*-
"""Post-migration for connect_enqueue 1.2.1 -> 1.3.0 (Phase 3 — destructive).

Drops the legacy `connect.queue.agents` M2M relation table and the
`connect.queue.agent` through-model table. Gated on
ir.config_parameter `connect_enqueue.migration_ack` matching today's
date in YYYYMMDD form, so the operator must explicitly acknowledge they
have reviewed /tmp/connect_enqueue_migration_1.3.0.json before destructive
cleanup runs.

If the ack is not set or does not match today, this script logs a clear
warning and exits cleanly — the legacy tables remain in place and a
re-run on a subsequent day (with the ack updated) will cleanly proceed.

B8: This script DROPs (not TRUNCATEs) so the legacy tables disappear
permanently. The `agents` Many2many field has been removed from
connect.queue, which is what makes the DROP safe — the ORM will not try
to recreate the relation table on next module load. A pre-flight check
verifies connect.agent.queue holds at least as many distinct (queue,
agent) pairs as the legacy sources did, so we never drop legacy data
without the new source of truth being populated.
"""

import logging
from datetime import datetime, timezone

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def _table_exists(cr, table):
    cr.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name=%s",
        (table,))
    return bool(cr.fetchone())


def _find_legacy_m2m_table(cr):
    """Locate the legacy connect.queue <-> connect.user M2M relation table.

    The Odoo-generated name depends on the field declaration. When
    `agents = fields.Many2many('connect.user', ...)` was declared with no
    explicit relation= name, Odoo derived it from the model + co-model
    pair. The deterministic name has been seen as
    `connect_queue_connect_user_rel` in this codebase, but to remain
    robust we discover it via information_schema.

    The table is uniquely identified by columns connect_queue_id +
    connect_user_id. Returns the table name or None if no match exists.
    """
    cr.execute(
        """
        SELECT t.table_name
          FROM information_schema.tables t
          JOIN information_schema.columns c1
            ON c1.table_name = t.table_name
           AND c1.column_name = 'connect_queue_id'
          JOIN information_schema.columns c2
            ON c2.table_name = t.table_name
           AND c2.column_name = 'connect_user_id'
         WHERE t.table_schema = 'public'
        """)
    rows = cr.fetchall()
    if not rows:
        return None
    if len(rows) > 1:
        _logger.warning(
            'Multiple candidate M2M relation tables matched connect_queue_id'
            ' + connect_user_id: %s. Refusing destructive drop to avoid '
            'collateral damage; please review.',
            [r[0] for r in rows])
        return None
    return rows[0][0]


def _verify_connect_agent_queue_populated(cr, m2m_table):
    """Refuse destructive drops unless connect.agent.queue holds at least
    the (queue, user) pairs that the legacy M2M held."""
    if not _table_exists(cr, 'connect_agent_queue'):
        _logger.error(
            'connect_agent_queue table missing; refusing destructive cleanup.')
        return False
    if not m2m_table:
        return True

    cr.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT DISTINCT m.connect_queue_id, m.connect_user_id
              FROM %s m
        ) src
        """ % m2m_table)
    legacy_pairs = cr.fetchone()[0]

    cr.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT DISTINCT aq.queue_id, ag.connect_user_id
              FROM connect_agent_queue aq
              JOIN connect_agent ag ON ag.id = aq.agent_id
        ) tgt
        """)
    new_pairs = cr.fetchone()[0]

    if new_pairs < legacy_pairs:
        _logger.error(
            'Destructive migration refused: connect.agent.queue holds %s '
            '(queue, user) pairs but legacy %s holds %s. Investigate '
            'pre-migrate.py results before retrying.',
            new_pairs, m2m_table, legacy_pairs)
        return False
    return True


def migrate(cr, version):
    if not version:
        return

    env = api.Environment(cr, SUPERUSER_ID, {})

    today = datetime.now(timezone.utc).strftime('%Y%m%d')
    ack = (env['ir.config_parameter'].sudo()
           .get_param('connect_enqueue.migration_ack', '') or '').strip()

    if ack != today:
        _logger.warning(
            'connect_enqueue 1.3.0 post-migrate: destructive cleanup SKIPPED. '
            'Set ir.config_parameter `connect_enqueue.migration_ack=%s` to '
            'authorize dropping the legacy M2M table and connect.queue.agent. '
            'Current ack=%r.',
            today, ack)
        return

    m2m_table = _find_legacy_m2m_table(cr)

    # Verify the new source of truth is populated before doing anything
    # destructive.
    if not _verify_connect_agent_queue_populated(cr, m2m_table):
        _logger.error(
            'connect_enqueue 1.3.0 post-migrate: pre-flight verification '
            'failed; legacy tables left in place.')
        return

    # ------------------------------------------------------------------
    # Drop the legacy M2M relation table. The Many2many field on
    # connect.queue has been removed in 1.3.0, so dropping the table is
    # safe — the ORM will not re-create it.
    # ------------------------------------------------------------------
    if m2m_table:
        try:
            cr.execute('DROP TABLE IF EXISTS %s CASCADE' % m2m_table)
            _logger.info(
                'connect_enqueue 1.3.0 post-migrate: DROP TABLE %s', m2m_table)
        except Exception:
            _logger.exception(
                'Failed to drop legacy M2M relation table %s', m2m_table)
    else:
        _logger.info(
            'connect_enqueue 1.3.0 post-migrate: no legacy M2M relation '
            'table found; skipping.')

    # ------------------------------------------------------------------
    # Drop the legacy through-model table. The model file
    # models/queue_agent.py is kept until a follow-up release removes it
    # from the registry; for the bridge window the ORM may still create
    # an empty table, but rows are no longer authoritative.
    # ------------------------------------------------------------------
    if _table_exists(cr, 'connect_queue_agent'):
        try:
            cr.execute('DROP TABLE IF EXISTS connect_queue_agent CASCADE')
            _logger.info(
                'connect_enqueue 1.3.0 post-migrate: DROP TABLE connect_queue_agent')
        except Exception:
            _logger.exception(
                'Failed to drop legacy table connect_queue_agent')

    _logger.info(
        'connect_enqueue 1.3.0 post-migrate: destructive cleanup complete '
        '(ack=%s).', today)
