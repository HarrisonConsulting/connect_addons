# -*- coding: utf-8 -*-
"""Pre-migration for connect_enqueue 1.3.0 -> 1.4.0 (Phase A — additive).

Three-phase migration with operator-ack gate. This file is Phase A only.

1. Create the new tables via ORM auto-init (manifest install side does
   this; we re-issue _auto_init for connect_task to install the
   entered_at trigger if Odoo's table creation came after our hook).
2. Copy every connect.queue.entry row -> new connect.task row,
   preserving entered_at exactly. State translation:
     waiting           -> pending
     connecting        -> offered (and synthesize a reservation)
     bridge_waiting    -> pending + is_bridge=True + bridge_entry_id
     connected         -> assigned (and synthesize accepted reservation)
     completed/abandoned/timed_out/failed -> same name
     callback_requested / callback_pending -> preserved via
                                              bridge_entry_id link;
                                              state pending until redeemed
3. Emit dry-run report to /tmp/connect_enqueue_migration_1.4.0.json AND
   attach as ir.attachment so Odoo.sh operators can read from the admin UI.

The destructive Phase C cleanup (drop legacy tables, drop presence/dnd
columns) is in post-migrate.py and gated on
ir.config_parameter `connect_enqueue.migration_ack_1_4_0` matching today.
"""

import base64
import json
import logging
from datetime import datetime, timezone, timedelta

from odoo import SUPERUSER_ID, api, fields

_logger = logging.getLogger(__name__)

REPORT_PATH = '/tmp/connect_enqueue_migration_1.4.0.json'

# Map legacy connect.queue.entry.status -> new connect.task.state.
# 'connecting' and 'connected' will get a synthesized reservation row.
_STATUS_MAP = {
    'waiting':            ('pending',   None),
    'connecting':         ('offered',   'offered'),
    'bridge_waiting':     ('pending',   None),  # bridge handled separately
    'connected':          ('assigned',  'accepted'),
    'completed':          ('completed', None),
    'abandoned':          ('abandoned', None),
    'callback_requested': ('pending',   None),
    'callback_pending':   ('pending',   None),
    'timed_out':          ('timed_out', None),
    'failed':             ('failed',    None),
}


def _table_exists(cr, table):
    cr.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name=%s",
        (table,))
    return bool(cr.fetchone())


def _read_legacy_entries(cr):
    """Read connect_queue_entry rows with NULL substitution for columns that
    may not exist on older databases. Returns list of tuples in the same
    column order as the wanted list below."""
    wanted = [
        'id', 'queue_id', 'caller_sid', 'caller_number', 'caller_from_uri',
        'status', 'entered_at', 'connected_at', 'ended_at', 'conference_sid',
        'assigned_agent_id', 'last_agent_id', 'abandoned_at',
        'callback_pin', 'callback_pin_expires_at', 'callback_sent_at',
        'callback_pin_redeemed_at', 'callback_attempts', 'callback_number',
        'callback_method', 'callback_requested', 'redeemer_call_sid',
        'outbound_call_sid',
    ]
    cr.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'connect_queue_entry'",
    )
    existing = {row[0] for row in cr.fetchall()}
    select_parts = [col if col in existing else f'NULL AS {col}' for col in wanted]
    cr.execute('SELECT %s FROM connect_queue_entry' % ', '.join(select_parts))
    return cr.fetchall()


def migrate(cr, version):
    if not version:
        return

    env = api.Environment(cr, SUPERUSER_ID, {})

    # S9: idempotency guard — re-running on a database that already has
    # tasks is a no-op. Operators may re-trigger the migration on a later
    # ack date; we should not double-create rows.
    cr.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_name = 'connect_task'")
    if cr.fetchone():
        cr.execute('SELECT COUNT(*) FROM connect_task')
        existing = cr.fetchone()[0]
        if existing > 0:
            _logger.info(
                '[migration:1.4.0] event=migrate kind=idempotent_skip '
                'task_count=%s reason=already_migrated', existing)
            return

    # S2: btree_gist defensively. The connect_task_reservation EXCLUDE
    # constraint compiles fine on stock PostgreSQL for `=`-based exclusion,
    # but Phase 1's connect.agent.activity.log EXCLUDE assumed the
    # extension. Creating it here is a no-op on systems where it already
    # exists; ensures both EXCLUDE constraints compile.
    try:
        cr.execute('CREATE EXTENSION IF NOT EXISTS btree_gist')
    except Exception:
        _logger.exception(
            '[migration:1.4.0] event=migrate_anomaly '
            'kind=btree_gist_install_failed')

    # Ensure the entered_at trigger is installed on connect_task. The
    # ORM table creation may run before our model hook on first load.
    try:
        env['connect.task']._auto_init()
    except Exception:
        _logger.exception(
            '[migration:1.4.0] event=migrate_anomaly '
            'kind=task_auto_init_failed')

    counts = {
        'entries_total': 0,
        'tasks_created': 0,
        'reservations_synthesized': 0,
        'unmapped_states': 0,
    }
    unmapped = []

    if not _table_exists(cr, 'connect_queue_entry'):
        _logger.info(
            '[migration:1.4.0] event=migrate kind=no_legacy_table; nothing '
            'to copy.')
        _emit_report(env, counts, unmapped)
        return

    # Read legacy entries straight via SQL — bypass ORM compute fields.
    # B7: include callback_* fields and outbound_call_sid / redeemer_call_sid
    # so in-flight PIN-redemption flows survive the migration.
    # Columns added in later 1.x minor releases may not exist on older
    # databases; _read_legacy_entries substitutes NULL for missing ones.
    rows = _read_legacy_entries(cr)
    counts['entries_total'] = len(rows)

    if not rows:
        _logger.info('[migration:1.4.0] event=migrate kind=no_legacy_entries; '
                     'skipping data copy.')
        _emit_report(env, counts, unmapped)
        return

    # connect.task is new in 1.4.0. During the very first upgrade pass the
    # model may not yet be in the registry (schema sync runs after pre-migrate).
    # connect_queue_entry is preserved; the post-migrate ack gate prevents
    # destructive cleanup until the operator confirms data is fully migrated.
    try:
        Task = env['connect.task'].sudo()
        Reservation = env['connect.task.reservation'].sudo()
        Agent = env['connect.agent'].sudo()
    except KeyError as e:
        _logger.error(
            '[migration:1.4.0] event=migrate_anomaly kind=model_unavailable '
            'model=%s not in registry; cannot migrate %d connect_queue_entry '
            'rows. connect_queue_entry is preserved — re-run upgrade after '
            'schema sync completes.',
            e.args[0], len(rows))
        _emit_report(env, counts, unmapped)
        return

    user_to_agent = {}

    def _agent_for_user(user_id):
        if not user_id:
            return False
        if user_id in user_to_agent:
            return user_to_agent[user_id]
        a = Agent.search([('connect_user_id', '=', user_id)], limit=1)
        user_to_agent[user_id] = a.id if a else False
        return user_to_agent[user_id]

    for row in rows:
        (entry_id, queue_id, caller_sid, caller_number, caller_from_uri,
         status, entered_at, connected_at, ended_at, conference_sid,
         assigned_user, last_user, abandoned_at,
         cb_pin, cb_pin_expires_at, cb_sent_at,
         cb_pin_redeemed_at, cb_attempts, cb_number,
         cb_method, cb_requested, redeemer_sid,
         outbound_sid) = row

        mapping = _STATUS_MAP.get(status)
        if not mapping:
            counts['unmapped_states'] += 1
            unmapped.append({'entry_id': entry_id, 'status': status})
            _logger.warning(
                '[migration:1.4.0] event=migrate_anomaly '
                'kind=unmapped_status entry_id=%s status=%s',
                entry_id, status)
            continue

        new_state, res_synth = mapping
        is_bridge = status in ('bridge_waiting',)
        assigned_agent_id = _agent_for_user(assigned_user)
        last_agent_id = _agent_for_user(last_user)

        try:
            task = Task.create({
                'queue_id': queue_id,
                'caller_sid': caller_sid,
                'caller_number': caller_number,
                'caller_from_uri': caller_from_uri,
                'state': new_state,
                'entered_at': entered_at,
                'ended_at': ended_at,
                'abandoned_at': abandoned_at,
                'is_bridge': is_bridge,
                'bridge_entry_id': entry_id,
                'conference_sid': conference_sid,
                'assigned_agent_id': assigned_agent_id,
                'last_agent_id': last_agent_id,
                'assigned_at': connected_at if new_state == 'assigned' else False,
                # B7: callback / PIN-redemption surface preservation.
                'callback_pin': cb_pin,
                'callback_pin_expires_at': cb_pin_expires_at,
                'callback_sent_at': cb_sent_at,
                'callback_pin_redeemed_at': cb_pin_redeemed_at,
                'callback_attempts': cb_attempts or 0,
                'callback_number': cb_number,
                'callback_method': cb_method or 'sms',
                'callback_requested': bool(cb_requested),
                'redeemer_call_sid': redeemer_sid,
                'outbound_call_sid': outbound_sid,
            })
            counts['tasks_created'] += 1
            _logger.info(
                '[migration:1.4.0] event=migrate source_table=connect_queue_entry '
                'source_id=%s target_table=connect_task target_id=%s '
                'state_from=%s state_to=%s',
                entry_id, task.id, status, new_state)
        except Exception:
            _logger.exception(
                '[migration:1.4.0] event=migrate_anomaly kind=task_create_failed '
                'entry_id=%s', entry_id)
            continue

        # Synthesize a reservation for in-flight states.
        if res_synth and assigned_agent_id:
            now = fields.Datetime.now()
            try:
                if res_synth == 'offered':
                    Reservation.create({
                        'task_id': task.id,
                        'agent_id': assigned_agent_id,
                        'state': 'offered',
                        'offered_at': now,
                        'timeout_at': now + timedelta(seconds=30),
                    })
                elif res_synth == 'accepted':
                    res = Reservation.create({
                        'task_id': task.id,
                        'agent_id': assigned_agent_id,
                        'state': 'accepted',
                        'offered_at': connected_at or now,
                        'accepted_at': connected_at or now,
                        'timeout_at': (connected_at or now) + timedelta(seconds=30),
                    })
                    task.write({'current_reservation_id': res.id})
                counts['reservations_synthesized'] += 1
            except Exception:
                _logger.exception(
                    '[migration:1.4.0] event=migrate_anomaly '
                    'kind=reservation_synth_failed entry_id=%s', entry_id)

    _emit_report(env, counts, unmapped)


def _emit_report(env, counts, unmapped):
    payload = {
        'counts': counts,
        'unmapped': unmapped,
        'completed_at': datetime.now(timezone.utc).isoformat(),
    }
    body = json.dumps(payload, indent=2, default=str)
    try:
        with open(REPORT_PATH, 'w') as fp:
            fp.write(body)
        _logger.info(
            '[migration:1.4.0] event=migrate kind=report_written path=%s',
            REPORT_PATH)
    except Exception:
        _logger.exception(
            '[migration:1.4.0] event=migrate_anomaly kind=report_write_failed')

    # Attach as ir.attachment so Odoo.sh admins can read it without shell.
    # B8: ir.attachment.datas is fields.Binary (base64-encoded). Hex-encoding
    # rendered as binary garbage in the admin UI; switch to base64 so the
    # ops team can read the dry-run report.
    try:
        env['ir.attachment'].sudo().create({
            'name': 'connect_enqueue_migration_1.4.0.json',
            'type': 'binary',
            'datas': base64.b64encode(body.encode('utf-8')),
            'mimetype': 'application/json',
            'description': (
                'connect_enqueue 1.4.0 pre-migrate dry-run report. '
                'Review counts.unmapped_states and the unmapped list '
                'before setting connect_enqueue.migration_ack_1_4_0.'),
        })
    except Exception:
        # Non-fatal: file copy is the primary surface; attachment is nice-to-have.
        _logger.exception(
            '[migration:1.4.0] event=migrate_anomaly kind=attachment_failed')
