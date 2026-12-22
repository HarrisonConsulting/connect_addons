# -*- coding: utf-8 -*-
"""Pre-migration for connect_enqueue 1.2.1 -> 1.3.0 (Phase 1 — additive).

Three-phase migration with operator-ack gate. This file is Phase 1 only.
- Promote every connect.user that appears in either `connect.queue.agents`
  M2M or `connect.queue.agent` through-model into a `connect.agent` row.
- Seed the activity catalog and ACW disposition reasons (handled by the
  manifest's data files; this script seeds initial activity logs and
  voice capacity rows).
- Create one `connect.agent.activity.log` per new agent derived from
  the inverse of `connect.agent._PRESENCE_MAP` over the user's current
  (presence_status, dnd_enabled).
- Seed `connect.agent.channel.capacity` (channel='voice', max_concurrent=1).
- Promote queue assignments into `connect.agent.queue` rows. Resolution:
    - Both M2M and through-model present: through-model wins (attributes).
    - M2M-only: defaults (weight=10, is_preferred=False).
    - Through-model orphan (user NOT in queue M2M): refuse unless
      ir.config_parameter `connect_enqueue.migration_promote_orphans` = 'true'.
- Emit dry-run report to /tmp/connect_enqueue_migration_1.3.0.json.

Phase 3 destructive cleanup (drop M2M column, drop legacy table) lives
in post-migrate.py and is gated on `connect_enqueue.migration_ack` matching
today's YYYYMMDD.
"""

import json
import logging
from datetime import datetime, timezone

from odoo import SUPERUSER_ID, api, fields

_logger = logging.getLogger(__name__)

# Inverse of connect.agent._PRESENCE_MAP.
# Multiple activities map to the same (presence, dnd) tuple — pick the
# canonical one for migration seed:
#   offline           -> activity_offline
#   available, !dnd   -> activity_ready
#   available,  dnd   -> activity_not_ready
#   on_call,  !dnd    -> activity_talking
#   on_call,   dnd    -> activity_reserved
_INVERSE_PRESENCE = {
    ('offline',   False): 'activity_offline',
    ('offline',   True):  'activity_offline',
    ('available', False): 'activity_ready',
    ('available', True):  'activity_not_ready',
    ('on_call',   False): 'activity_talking',
    ('on_call',   True):  'activity_reserved',
    ('on_hold',   False): 'activity_talking',
    ('on_hold',   True):  'activity_reserved',
}

REPORT_PATH = '/tmp/connect_enqueue_migration_1.3.0.json'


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


def _find_legacy_m2m_table(cr):
    """Locate the legacy connect.queue <-> connect.user M2M relation table
    by columns (connect_queue_id, connect_user_id) — this avoids guessing
    Odoo's auto-generated relation name."""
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
    return rows[0][0] if len(rows) == 1 else None


def _read_m2m_assignments(cr):
    """Return list of (queue_id, user_id) from the legacy M2M table."""
    table = _find_legacy_m2m_table(cr)
    if not table:
        return []
    cr.execute(
        'SELECT connect_queue_id, connect_user_id FROM %s' % table)
    return list(cr.fetchall())


def _read_through_assignments(cr):
    """Return list of (queue_id, user_id, weight, is_preferred) from
    the legacy through-model.
    """
    if not _table_exists(cr, 'connect_queue_agent'):
        return []
    cr.execute(
        'SELECT queue_id, user_id, weight, is_preferred '
        'FROM connect_queue_agent')
    return list(cr.fetchall())


def migrate(cr, version):
    if not version:
        return

    env = api.Environment(cr, SUPERUSER_ID, {})

    # ------------------------------------------------------------------
    # 1. Collect legacy assignment pairs from both sources.
    # ------------------------------------------------------------------
    m2m_pairs = _read_m2m_assignments(cr)
    through_rows = _read_through_assignments(cr)

    m2m_set = {(q, u) for (q, u) in m2m_pairs}
    through_map = {(q, u): {'weight': w, 'is_preferred': p}
                   for (q, u, w, p) in through_rows}

    # All distinct user ids across both sources.
    user_ids = sorted({u for (_q, u) in m2m_set} |
                      {u for (_q, u) in through_map.keys()})

    # ------------------------------------------------------------------
    # 2. Resolve orphans (through-model rows whose user is NOT in the M2M
    #    for that queue).
    # ------------------------------------------------------------------
    orphans = []
    attribute_conflicts = []
    for (q, u), attrs in through_map.items():
        if (q, u) not in m2m_set:
            orphans.append({'queue_id': q, 'user_id': u, 'attrs': attrs})
        elif attrs['weight'] != 10 or attrs['is_preferred']:
            attribute_conflicts.append(
                {'queue_id': q, 'user_id': u, 'attrs': attrs})

    promote_orphans = (env['ir.config_parameter'].sudo()
                       .get_param(
                           'connect_enqueue.migration_promote_orphans',
                           'false').lower() == 'true')

    counts = {
        'm2m_pairs': len(m2m_set),
        'through_rows': len(through_map),
        'unique_users': len(user_ids),
        'orphans': len(orphans),
        'attribute_conflicts': len(attribute_conflicts),
        'promote_orphans': promote_orphans,
    }

    # Always emit the dry-run report.
    try:
        with open(REPORT_PATH, 'w') as fp:
            json.dump({
                'orphans': orphans,
                'attribute_conflicts': attribute_conflicts,
                'counts': counts,
            }, fp, indent=2, default=str)
        _logger.info('Migration dry-run report written to %s', REPORT_PATH)
    except Exception:
        _logger.exception('Failed to write migration dry-run report')

    if orphans and not promote_orphans:
        from odoo.exceptions import UserError
        raise UserError(
            'connect_enqueue 1.3.0 migration refuses to discard %d orphan '
            'through-model assignments (users present in connect.queue.agent '
            'but NOT in connect.queue.agents M2M for the same queue). '
            'Review %s. To accept and promote them with default attributes, '
            'set ir.config_parameter `connect_enqueue.migration_promote_orphans=true`.'
            % (len(orphans), REPORT_PATH))

    # ------------------------------------------------------------------
    # 3. Create connect.agent rows (idempotent).
    # ------------------------------------------------------------------
    agent_by_user = {}
    if user_ids:
        existing = env['connect.agent'].search(
            [('connect_user_id', 'in', user_ids)])
        for ag in existing:
            agent_by_user[ag.connect_user_id.id] = ag.id
        to_create = [{'connect_user_id': uid}
                     for uid in user_ids if uid not in agent_by_user]
        if to_create:
            new_agents = env['connect.agent'].create(to_create)
            for ag in new_agents:
                agent_by_user[ag.connect_user_id.id] = ag.id
        _logger.info(
            'Migration: %d agents now exist (%d new, %d pre-existing)',
            len(agent_by_user), len(to_create),
            len(agent_by_user) - len(to_create))

    # ------------------------------------------------------------------
    # 4. Seed initial activity log per new agent + voice capacity row.
    # ------------------------------------------------------------------
    now = fields.Datetime.now()
    if user_ids:
        users = env['connect.user'].browse(user_ids)
        for user in users:
            agent_id = agent_by_user.get(user.id)
            if not agent_id:
                continue
            agent = env['connect.agent'].browse(agent_id)
            # Seed initial log if none exists.
            if not agent.current_log_id:
                xmlid = _INVERSE_PRESENCE.get(
                    (user.presence_status or 'offline',
                     bool(user.dnd_enabled)),
                    'activity_offline')
                activity = env.ref(
                    f'connect_enqueue.{xmlid}',
                    raise_if_not_found=False)
                if not activity:
                    activity = env.ref(
                        'connect_enqueue.activity_offline',
                        raise_if_not_found=False)
                if activity:
                    log = env['connect.agent.activity.log'].create({
                        'agent_id': agent.id,
                        'activity_id': activity.id,
                        'started_at': now,
                        'source': 'migration',
                    })
                    agent.write({
                        'activity_id': activity.id,
                        'current_log_id': log.id,
                    })
            # Seed voice capacity if not already present.
            cap = env['connect.agent.channel.capacity'].search([
                ('agent_id', '=', agent.id),
                ('channel', '=', 'voice'),
            ], limit=1)
            if not cap:
                env['connect.agent.channel.capacity'].create({
                    'agent_id': agent.id,
                    'channel': 'voice',
                    'max_concurrent': 1,
                })

    # ------------------------------------------------------------------
    # 5. Promote queue assignments into connect.agent.queue.
    # ------------------------------------------------------------------
    pairs = sorted(m2m_set | set(through_map.keys()))
    created_assignments = 0
    for (q, u) in pairs:
        agent_id = agent_by_user.get(u)
        if not agent_id:
            continue
        if (q, u) in through_map:
            attrs = through_map[(q, u)]
            # S5: `attrs.get('weight') or 10` silently rewrote weight=0 to
            # weight=10, erasing operator intent. Treat None as missing,
            # 0 as a valid value.
            raw_weight = attrs.get('weight')
            weight = 10 if raw_weight is None else raw_weight
            is_pref = bool(attrs.get('is_preferred'))
        else:
            weight, is_pref = 10, False
        existing = env['connect.agent.queue'].search([
            ('agent_id', '=', agent_id),
            ('queue_id', '=', q),
        ], limit=1)
        if not existing:
            env['connect.agent.queue'].create({
                'agent_id': agent_id,
                'queue_id': q,
                'weight': weight,
                'is_preferred': is_pref,
            })
            created_assignments += 1

    counts['agent_queue_created'] = created_assignments
    _logger.info(
        'Migration 1.3.0 Phase 1: %d connect.agent.queue rows created '
        '(orphans=%d, conflicts=%d, promote_orphans=%s)',
        created_assignments, len(orphans), len(attribute_conflicts),
        promote_orphans)

    # Re-write the report with final counts.
    try:
        with open(REPORT_PATH, 'w') as fp:
            json.dump({
                'orphans': orphans,
                'attribute_conflicts': attribute_conflicts,
                'counts': counts,
                'completed_at': datetime.now(timezone.utc).isoformat(),
            }, fp, indent=2, default=str)
    except Exception:
        _logger.exception('Failed to update migration dry-run report')
