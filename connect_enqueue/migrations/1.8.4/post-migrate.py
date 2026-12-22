# -*- coding: utf-8 -*-
"""1.8.4 post-migrate — Q3 team-scoping data backfill.

Wave 1 (1.8.0) added the model + schema + Unassigned seed; Wave 2
(1.8.1) added the record rules + supervisor group restructure +
auto-managed scoped/unscoped derived groups + ir.config_parameter
fallback. This script fills in pre-existing rows with team
membership.

Per Odoo's migration runner (cf. /mnt/odoo/19.0/odoo/odoo/modules/
migration.py compare()), a script in ``migrations/X/`` fires when
``installed_version < X <= current_version``. The data backfill
shipped originally in 1.8.2 under ``migrations/1.8.1/`` and was
SKIPPED on every upgrade because the source version was already
>= 1.8.1 by the time 1.8.2 landed. Relocated to 1.8.4 so it fires
on the 1.8.3 → 1.8.4 upgrade for already-deployed tenants and on
any older → 1.8.4+ upgrade for fresh ones. The script is
idempotent so re-runs are safe even on tenants where it
accidentally landed earlier.

Order matters (PRD §6):

  1. Confirm ``connect_enqueue.team_unassigned`` is loaded — fail
     hard if missing.
  2. Backfill ``connect.queue.team_id`` to Unassigned where NULL.
  3. Backfill ``connect.task.team_id`` from queue.team_id where NULL
     (the related-stored field is normally auto-recomputed; the
     UPDATE is defense-in-depth).
  4. Backfill ``connect.task.original_team_id`` = team_id where NULL
     for historical tasks (no escalation history pre-1.8.0; safe).
  5. Backfill ``connect_agent_team_rel`` — every agent without any
     team gets the Unassigned team.
  6. Recompute auto-managed scoped/unscoped supervisor groups for
     every user currently in ``group_connect_supervisor`` so the
     derived membership reflects each supervisor's connect_team_ids
     without waiting on a res.users.write trigger.
  7. WARNING per supervisor whose connect_team_ids is empty
     post-recompute (operator checklist on day-of-upgrade).

Idempotency: every UPDATE has a ``WHERE … IS NULL`` guard, the
INSERT uses ``NOT EXISTS``, and the recompute is itself idempotent.
Re-running ``-u connect_enqueue`` is a data-side no-op.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def _resolve_unassigned_id(cr):
    """Return the DB id of ``connect_enqueue.team_unassigned`` or
    raise. The seed is a hard precondition for the backfill — without
    it the backfill cannot point queues/tasks/agents anywhere.
    """
    cr.execute("""
        SELECT res_id FROM ir_model_data
         WHERE module = %s AND name = %s
    """, ('connect_enqueue', 'team_unassigned'))
    row = cr.fetchone()
    if not row:
        raise RuntimeError(
            '[migration:1.8.4] connect_enqueue.team_unassigned is '
            'not loaded. data/team_default.xml must load before the '
            'post-migrate runs. Aborting backfill.')
    return row[0]


def migrate(cr, version):
    if not version:
        # Fresh install — nothing to backfill.
        return

    unassigned_id = _resolve_unassigned_id(cr)

    # 2. Queue backfill — every queue without a team gets Unassigned.
    cr.execute("""
        UPDATE connect_queue
           SET team_id = %s
         WHERE team_id IS NULL
    """, (unassigned_id,))
    queues_backfilled = cr.rowcount or 0

    # 3. Task backfill — copy team from queue. The related-stored
    # field reload during -u does this too, but explicit is safe.
    cr.execute("""
        UPDATE connect_task t
           SET team_id = q.team_id
          FROM connect_queue q
         WHERE t.queue_id = q.id
           AND t.team_id IS NULL
    """)
    tasks_backfilled = cr.rowcount or 0

    # 4. Snapshot original_team_id for historical tasks. No escalation
    # history exists pre-1.8.0, so original_team_id == team_id is the
    # correct snapshot for every legacy row.
    cr.execute("""
        UPDATE connect_task
           SET original_team_id = team_id
         WHERE original_team_id IS NULL
           AND team_id IS NOT NULL
    """)
    tasks_original_backfilled = cr.rowcount or 0

    # 5. Agent <-> team membership. Every existing agent without any
    # team row gets the Unassigned team. NOT EXISTS guard keeps the
    # INSERT idempotent.
    cr.execute("""
        INSERT INTO connect_agent_team_rel (agent_id, team_id)
        SELECT a.id, %s
          FROM connect_agent a
         WHERE NOT EXISTS (
             SELECT 1 FROM connect_agent_team_rel r
              WHERE r.agent_id = a.id)
    """, (unassigned_id,))
    agents_backfilled = cr.rowcount or 0

    # 6. Recompute auto-managed scoped/unscoped supervisor groups
    # for every current supervisor. Without this, no user is in
    # _scoped or _unscoped until they trigger a res.users.write —
    # which would leave every supervisor seeing nothing on day-of-
    # upgrade until manually touched.
    #
    # Use the env (not raw SQL) so the helper from Wave 2 runs and
    # honors the ir.config_parameter fallback_mode. Odoo 19 uses
    # ``group_ids`` (precedent: /mnt/odoo/19.0/odoo/odoo/addons/
    # base/models/res_users.py:257); the search domain matches.
    env = api.Environment(cr, SUPERUSER_ID, {})
    sup = env.ref(
        'connect_enqueue.group_connect_supervisor',
        raise_if_not_found=False)
    supervisors_recomputed = 0
    empty_team_supervisors = 0
    if sup:
        supervisors = env['res.users'].search(
            [('group_ids', '=', sup.id)])
        if supervisors:
            supervisors._recompute_team_scope_groups()
            supervisors_recomputed = len(supervisors)
            # 7. Per-supervisor warning for empty connect_team_ids.
            # Recompute already ran; read the field state directly.
            for user in supervisors:
                if not user.connect_team_ids:
                    empty_team_supervisors += 1
                    _logger.warning(
                        '[migration:1.8.4] event=supervisor_no_team '
                        'user_id=%s login=%s',
                        user.id, user.login)
    else:
        _logger.warning(
            '[migration:1.8.4] event=supervisor_group_missing '
            'name=connect_enqueue.group_connect_supervisor')

    _logger.info(
        '[migration:1.8.4] event=team_scope_backfill '
        'queues_backfilled=%s tasks_backfilled=%s '
        'tasks_original_backfilled=%s agents_backfilled=%s '
        'supervisors_recomputed=%s empty_team_supervisors=%s '
        'unassigned_id=%s',
        queues_backfilled, tasks_backfilled,
        tasks_original_backfilled, agents_backfilled,
        supervisors_recomputed, empty_team_supervisors,
        unassigned_id)
