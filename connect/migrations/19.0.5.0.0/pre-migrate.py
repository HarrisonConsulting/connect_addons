# -*- coding: utf-8 -*-
"""Hand the queue and campaign engines from connect_enqueue and connect_callout
to connect, connect_twilio and connect_pbx.

retire_map.csv names every external id, constraint and relation the two
modules hold, and the module (and name) that owns it now. The queue job
channels have no new owner: connect does not depend on queue_job, so they
stay as runner configuration under their new names without an external id. Rows are moved by
exact name; a row whose new home already holds that name for the same record
is dropped, since the new owner already records it, and one naming a
different record stops the upgrade. Anything the map does not name stops the
upgrade, so no record is left to be deleted with a module it no longer
belongs to.
"""

import csv
import logging
import os

_logger = logging.getLogger(__name__)

RETIRED = ('connect_enqueue', 'connect_callout')

# connect_enqueue.<key> settings the queue engine reads as connect.queue.<key>.
SETTING_KEYS = (
    'pending_sweep_batch', 'pending_sweep_last_run', 'team_scope.fallback_mode',
    'sl_alert_quiet_period_minutes', 'sl_alert_cron_last_run', 'reservation_reconciler_last_run',
    'reconciler_grace_sec', 'max_talk_seconds', 'idle_session_reconciler_last_run',
    'health_snapshot_latest', 'ewt_cron_last_run', 'aging_cron_last_run',
    'activity_reconciler_last_run', 'stale_pending_batch', 'reservation_reconciler_grace_sec',
    'reservation_reconciler_batch', 'priority_recompute_batch', 'metrics_writer_last_run',
    'health_check_last_run', 'channel_error_threshold_per_minute', 'migration_promote_orphans',
)

JOB_CHANNELS = (('twilio_queue', 'connect_queue'), ('twilio_queue_retry', 'connect_queue_retry'))


def _map():
    path = os.path.join(os.path.dirname(__file__), 'retire_map.csv')
    with open(path, encoding='utf-8') as fh:
        return list(csv.DictReader(fh))


def _module_ids(cr, names):
    cr.execute('SELECT name, id FROM ir_module_module WHERE name IN %s', [tuple(names)])
    return dict(cr.fetchall())


def _move_xmlids(cr, rows):
    """Move each named external id. When the new owner already holds the
    name, the old row is dropped only if both name the same record. A row
    with no new owner loses its external id and the record stays, unowned,
    so no module's update deletes it."""
    moved = dropped = 0
    for row in rows:
        if not row['new_module']:
            cr.execute(
                'DELETE FROM ir_model_data WHERE module = %s AND name = %s',
                [row['old_module'], row['old_name']])
            dropped += cr.rowcount
            continue
        cr.execute(
            'SELECT model, res_id FROM ir_model_data WHERE module = %s AND name = %s',
            [row['new_module'], row['new_name']])
        held = cr.fetchone()
        if held:
            cr.execute(
                'SELECT model, res_id FROM ir_model_data WHERE module = %s AND name = %s',
                [row['old_module'], row['old_name']])
            old = cr.fetchone()
            if old and old != held:
                raise RuntimeError(
                    '%s.%s names %s(%s) but %s.%s already names %s(%s)' % (
                        row['old_module'], row['old_name'], old[0], old[1],
                        row['new_module'], row['new_name'], held[0], held[1]))
            cr.execute(
                'DELETE FROM ir_model_data WHERE module = %s AND name = %s',
                [row['old_module'], row['old_name']])
            dropped += cr.rowcount
            continue
        cr.execute(
            'UPDATE ir_model_data SET module = %s, name = %s WHERE module = %s AND name = %s',
            [row['new_module'], row['new_name'], row['old_module'], row['old_name']])
        moved += cr.rowcount
    return moved, dropped


def _move_owned(cr, table, rows, ids):
    """Move each named constraint or relation. When the new owner already
    holds the name, the old row is dropped only if both describe the same
    model (and, for a constraint, the same kind)."""
    columns = 'model, type' if table == 'ir_model_constraint' else 'model'
    moved = dropped = 0
    for row in rows:
        old_id, new_id = ids[row['old_module']], ids[row['new_module']]
        cr.execute(
            'SELECT {} FROM {} WHERE module = %s AND name = %s'.format(columns, table),
            [new_id, row['new_name']])
        held = cr.fetchone()
        if held:
            cr.execute(
                'SELECT {} FROM {} WHERE module = %s AND name = %s'.format(columns, table),
                [old_id, row['old_name']])
            old = cr.fetchone()
            if old and old != held:
                raise RuntimeError(
                    '%s %s of %s describes %s but %s already holds it as %s' % (
                        table, row['old_name'], row['old_module'], old,
                        row['new_module'], held))
            cr.execute(
                'DELETE FROM {} WHERE module = %s AND name = %s'.format(table),
                [old_id, row['old_name']])
            dropped += cr.rowcount
            continue
        cr.execute(
            'UPDATE {} SET module = %s, name = %s WHERE module = %s AND name = %s'.format(table),
            [new_id, row['new_name'], old_id, row['old_name']])
        moved += cr.rowcount
    return moved, dropped


def _blank_moved_extensions(cr, rows):
    """Empty every moved extension view until its new module loads it again.

    Its stored arch still names fields the retired module defined; left as
    it is, validating the core view it extends would fail before the module
    that now defines those fields has loaded. A view its new module no
    longer declares is removed at the end of the update, as any undeclared
    view is.
    """
    names = [(r['new_module'], r['new_name']) for r in rows if r['model'] == 'ir.ui.view']
    if not names:
        return 0
    cr.execute(
        """
        UPDATE ir_ui_view v SET arch_db = jsonb_build_object('en_US', '<data/>')
          FROM ir_model_data d
         WHERE d.model = 'ir.ui.view' AND d.res_id = v.id
           AND v.inherit_id IS NOT NULL
           AND (d.module, d.name) IN %s
        """, [tuple(names)])
    return cr.rowcount


def _rename_settings(cr):
    for key in SETTING_KEYS:
        cr.execute(
            """
            UPDATE ir_config_parameter SET key = %s
             WHERE key = %s
               AND NOT EXISTS (SELECT 1 FROM ir_config_parameter WHERE key = %s)
            """,
            ['connect.queue.' + key, 'connect_enqueue.' + key, 'connect.queue.' + key])
        cr.execute('DELETE FROM ir_config_parameter WHERE key = %s', ['connect_enqueue.' + key])


def _rename_job_channels(cr):
    cr.execute("SELECT to_regclass('queue_job_channel'), to_regclass('queue_job')")
    channel_table, job_table = cr.fetchone()
    if not channel_table:
        return
    for old, new in JOB_CHANNELS:
        cr.execute(
            """
            UPDATE queue_job_channel
               SET name = %s, complete_name = 'root.' || %s
             WHERE name = %s
               AND NOT EXISTS (SELECT 1 FROM queue_job_channel WHERE name = %s)
            """, [new, new, old, new])
        if job_table:
            cr.execute(
                """
                UPDATE queue_job SET channel = %s
                 WHERE channel = %s AND state NOT IN ('done', 'cancelled', 'failed')
                """, ['root.' + new, 'root.' + old])


def _assert_nothing_left(cr, ids):
    cr.execute(
        'SELECT module, name, model FROM ir_model_data WHERE module IN %s ORDER BY 1, 2',
        [RETIRED])
    left = cr.fetchall()
    retired_ids = tuple(ids[name] for name in RETIRED if name in ids)
    for table in ('ir_model_constraint', 'ir_model_relation'):
        cr.execute('SELECT %s, name, module FROM {} WHERE module IN %s'.format(table),
                   [table, retired_ids])
        left += cr.fetchall()
    if left:
        raise RuntimeError(
            'retire_map.csv does not name %d record(s) the retired modules hold: %s'
            % (len(left), ', '.join('%s.%s' % (m, n) for m, n, _x in left[:20])))


def migrate(cr, version):
    ids = _module_ids(cr, RETIRED + ('connect', 'connect_twilio', 'connect_pbx'))
    cr.execute(
        "SELECT name FROM ir_module_module WHERE name IN %s AND state IN ('installed', 'to upgrade')",
        [RETIRED])
    if not cr.fetchall():
        return
    for needed in ('connect_twilio', 'connect_pbx'):
        if needed not in ids:
            raise RuntimeError('%s must be present to receive the queue records' % needed)
    rows = _map()
    xmlids = [r for r in rows if r['model'] not in ('ir_model_constraint', 'ir_model_relation')]
    xmlid_moves = _move_xmlids(cr, xmlids)
    constraint_moves = _move_owned(
        cr, 'ir_model_constraint', [r for r in rows if r['model'] == 'ir_model_constraint'], ids)
    relation_moves = _move_owned(
        cr, 'ir_model_relation', [r for r in rows if r['model'] == 'ir_model_relation'], ids)
    blanked = _blank_moved_extensions(cr, xmlids)
    _rename_settings(cr)
    _rename_job_channels(cr)
    _assert_nothing_left(cr, ids)
    _logger.info(
        'queue engines handed to connect: xmlids moved %s dropped %s, constraints %s/%s, '
        'relations %s/%s, extension views blanked %s',
        *(xmlid_moves + constraint_moves + relation_moves + (blanked,)))
