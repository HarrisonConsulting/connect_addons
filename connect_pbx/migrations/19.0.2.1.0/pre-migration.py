"""Hand connect_pbx's Twilio routing extensions to connect_pbx_twilio.

connect_pbx no longer depends on connect_twilio. The fields, views and model
inheritances it added to Twilio routing models (and the two fields on
neutral models that point at them) now live in the auto_install bridge
connect_pbx_twilio. Re-labelling their identities before connect_pbx loads
keeps the end of the update from deleting them, and so keeps their columns
and rows; the bridge, queued to install in the same update, then owns them.

Forward-only and idempotent. Every name is listed exactly.
"""

import json
import logging

from odoo import SUPERUSER_ID, api
from odoo.modules.module import get_module_path

_logger = logging.getLogger(__name__)

OLD = 'connect_pbx'
BRIDGE = 'connect_pbx_twilio'
BRIDGE_REQUIRES = ('connect_twilio',)
COUNTS_KEY = 'connect_pbx.migration_19_0_2_1_0.counts'

MOVED_MODELS = (
    'connect.twilio.callflow', 'connect.twilio.callflow_choice',
    'connect.twilio.number', 'connect.twilio.exten', 'connect.twilio.twiml',
)

MOVED_XMLIDS = (
    # ir.model.fields on Twilio routing models
    'field_connect_twilio_callflow__active',
    'field_connect_twilio_callflow__after_hours_audio_id',
    'field_connect_twilio_callflow__after_hours_preview',
    'field_connect_twilio_callflow__after_hours_voicemail',
    'field_connect_twilio_callflow__business_hours_enabled',
    'field_connect_twilio_callflow__business_hours_end',
    'field_connect_twilio_callflow__business_hours_start',
    'field_connect_twilio_callflow__business_hours_timezone',
    'field_connect_twilio_callflow__display_name',
    'field_connect_twilio_callflow__id',
    'field_connect_twilio_callflow__invalid_input_audio_id',
    'field_connect_twilio_callflow__invalid_input_preview',
    'field_connect_twilio_callflow__prompt_audio_id',
    'field_connect_twilio_callflow__prompt_preview',
    'field_connect_twilio_callflow__schedule_id',
    'field_connect_twilio_callflow__voicemail_audio_id',
    'field_connect_twilio_callflow__voicemail_box_id',
    'field_connect_twilio_callflow__voicemail_preview',
    'field_connect_twilio_callflow_choice__display_name',
    'field_connect_twilio_callflow_choice__id',
    'field_connect_twilio_exten__display_name',
    'field_connect_twilio_exten__id',
    'field_connect_twilio_number__display_name',
    'field_connect_twilio_number__id',
    'field_connect_twilio_twiml__display_name',
    'field_connect_twilio_twiml__id',
    'field_connect_twilio_twiml__referenced_audio_ids',
    # ir.model.fields on neutral models that point at Twilio routing
    'field_connect_call__callflow_id',
    'field_connect_user__callerid_number',
    # ir.ui.view
    'callflow_form_audio',
    'twiml_search_audio',
    # ir.model.inherit
    'model_inherit__connect_twilio_callflow__connect_audio_referrer_mixin',
    'model_inherit__connect_twilio_callflow__connect_tts_mixin',
    'model_inherit__connect_twilio_callflow_choice__connect_audio_referrer_mixin',
    'model_inherit__connect_twilio_exten__connect_audio_referrer_mixin',
    'model_inherit__connect_twilio_exten__connect_tts_mixin',
    'model_inherit__connect_twilio_number__connect_audio_referrer_mixin',
    'model_inherit__connect_twilio_twiml__connect_audio_referrer_mixin',
)

MOVED_RELATIONS = ('connect_audio_connect_twilio_twiml_rel',)

# The foreign keys of every moved many2one and of the moved relation table.
MOVED_CONSTRAINTS = (
    'connect_call_callflow_id_fkey',
    'connect_user_callerid_number_fkey',
    'connect_twilio_callflow_after_hours_audio_id_fkey',
    'connect_twilio_callflow_invalid_input_audio_id_fkey',
    'connect_twilio_callflow_prompt_audio_id_fkey',
    'connect_twilio_callflow_schedule_id_fkey',
    'connect_twilio_callflow_voicemail_audio_id_fkey',
    'connect_twilio_callflow_voicemail_box_id_fkey',
    'connect_audio_connect_twilio_twiml_connect_twilio_twiml_id_fkey',
    'connect_audio_connect_twilio_twiml_rel_connect_audio_id_fkey',
)

# Stored columns the moved fields keep, by table; read back by end-migration.
MOVED_COLUMNS = {
    'connect_twilio_callflow': (
        'active', 'after_hours_audio_id', 'after_hours_voicemail',
        'business_hours_enabled', 'business_hours_end', 'business_hours_start',
        'business_hours_timezone', 'invalid_input_audio_id', 'prompt_audio_id',
        'schedule_id', 'voicemail_audio_id', 'voicemail_box_id',
    ),
    'connect_twilio_number': (),
    'connect_twilio_exten': (),
    'connect_twilio_twiml': (),
    'connect_call': ('callflow_id',),
    'connect_user': ('callerid_number',),
    'connect_audio_connect_twilio_twiml_rel': (
        'connect_twilio_twiml_id', 'connect_audio_id'),
}


def snapshot(cr):
    """{table: {'rows': row count, column: rows holding a value}} for
    MOVED_COLUMNS.

    The hand-over can only lower these numbers: a dropped table, a dropped or
    recreated column, a deleted row or a nulled reference. Calls and edits
    served while the update runs only raise them, by adding rows or stamping
    a call's empty Call Flow, so the end-migration compares with >= and holds
    with traffic flowing between the two snapshots.
    """
    result = {}
    for table, columns in MOVED_COLUMNS.items():
        cr.execute("SELECT to_regclass(%s) IS NOT NULL", (table,))
        if not cr.fetchone()[0]:
            continue
        counts = ''.join(', count("%s")' % c for c in columns)
        cr.execute('SELECT count(*)%s FROM "%s"' % (counts, table))
        result[table] = dict(zip(('rows',) + columns, cr.fetchone()))
    return result


def _module_id(cr, name):
    cr.execute("SELECT id FROM ir_module_module WHERE name = %s", (name,))
    row = cr.fetchone()
    return row[0] if row else None


def _mark_to_install(cr, bridge, requires):
    """Queue an auto_install bridge on upgrade.

    auto_install only fires when a dependency is itself 'to install', which an
    upgrade never produces. The required modules count when installed or
    being upgraded in this same update.
    """
    cr.execute(
        """
        UPDATE ir_module_module
           SET state = 'to install'
         WHERE name = %s AND state = 'uninstalled'
           AND (SELECT count(*) FROM ir_module_module
                 WHERE name = ANY(%s) AND state IN ('installed', 'to upgrade')) = %s
        """,
        (bridge, list(requires), len(requires)),
    )
    return cr.rowcount


def hand_over_constraints(cr, old_id, bridge_id):
    """Give the bridge the constraint rows of MOVED_CONSTRAINTS; return how many."""
    cr.execute(
        "UPDATE ir_model_constraint SET module = %s WHERE module = %s AND name = ANY(%s)",
        (bridge_id, old_id, list(MOVED_CONSTRAINTS)),
    )
    return cr.rowcount


def constraints_left(cr, old_id):
    """Names of the constraint rows module `old_id` still owns on a column of
    a moved field, or on the relation table of a moved many2many.

    The moved fields are those whose xmlid the bridge now holds. A row counts
    when a live database constraint of that name sits on such a column or
    table; uninstalling its owner would drop it from under the bridge.
    """
    cr.execute(
        """
        SELECT f.model, f.name, f.relation_table
          FROM ir_model_fields f
          JOIN ir_model_data d ON d.res_id = f.id AND d.model = 'ir.model.fields'
         WHERE d.module = %s AND d.name = ANY(%s) AND f.store
        """,
        (BRIDGE, list(MOVED_XMLIDS)),
    )
    columns, tables = [], []
    for model, name, relation_table in cr.fetchall():
        columns.append('%s.%s' % (model.replace('.', '_'), name))
        if relation_table:
            tables.append(relation_table)
    cr.execute(
        """
        SELECT DISTINCT c.name
          FROM ir_model_constraint c
          JOIN pg_constraint con ON con.conname = c.name
          JOIN pg_class t ON t.oid = con.conrelid
                         AND t.relnamespace = current_schema::regnamespace
          JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(con.conkey)
         WHERE c.module = %s
           AND (t.relname::text || '.' || a.attname::text = ANY(%s)
                OR t.relname::text = ANY(%s))
        """,
        (old_id, columns, tables),
    )
    return sorted(name for (name,) in cr.fetchall())


def migrate(cr, version):
    if not version:
        return
    if not get_module_path(BRIDGE):
        raise RuntimeError(
            'connect_pbx %s needs the %s addon on the addons path; it carries '
            'the Twilio routing extensions this version hands over.' % (version, BRIDGE))

    if _module_id(cr, BRIDGE) is None:
        api.Environment(cr, SUPERUSER_ID, {})['ir.module.module'].update_list()
    bridge_id = _module_id(cr, BRIDGE)
    old_id = _module_id(cr, OLD)
    if bridge_id is None:
        raise RuntimeError('No ir_module_module row for %s after updating the module list.' % BRIDGE)

    cr.execute(
        "INSERT INTO ir_config_parameter (key, value, create_uid, write_uid, create_date, write_date) "
        "VALUES (%s, %s, 1, 1, now() at time zone 'UTC', now() at time zone 'UTC') "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (COUNTS_KEY, json.dumps(snapshot(cr))),
    )

    cr.execute(
        """
        UPDATE ir_model_data old
           SET module = %s
         WHERE old.module = %s AND old.name = ANY(%s)
           AND NOT EXISTS (SELECT 1 FROM ir_model_data new
                            WHERE new.module = %s AND new.name = old.name)
        """,
        (BRIDGE, OLD, list(MOVED_XMLIDS), BRIDGE),
    )
    xmlids = cr.rowcount
    cr.execute(
        "UPDATE ir_model_relation SET module = %s WHERE module = %s AND name = ANY(%s)",
        (bridge_id, old_id, list(MOVED_RELATIONS)),
    )
    relations = cr.rowcount
    constraints = hand_over_constraints(cr, old_id, bridge_id)

    cr.execute(
        """
        SELECT d.name FROM ir_model_data d
          JOIN ir_model_fields f ON f.id = d.res_id
         WHERE d.module = %s AND d.model = 'ir.model.fields'
           AND (f.model = ANY(%s) OR f.relation = ANY(%s))
        """,
        (OLD, list(MOVED_MODELS), list(MOVED_MODELS)),
    )
    left = [name for (name,) in cr.fetchall()]
    if left:
        raise AssertionError(
            '%s still owns fields of Twilio routing models: %s' % (OLD, ', '.join(sorted(left))))
    left = constraints_left(cr, old_id)
    if left:
        raise AssertionError(
            '%s still owns constraints on moved columns: %s' % (OLD, ', '.join(left)))

    queued = _mark_to_install(cr, BRIDGE, BRIDGE_REQUIRES)
    cr.execute("SELECT state FROM ir_module_module WHERE id = %s", (bridge_id,))
    state = cr.fetchone()[0]
    if state not in ('to install', 'installed', 'to upgrade'):
        raise AssertionError('%s is %s; it must install in this update.' % (BRIDGE, state))

    _logger.info(
        'connect_pbx 19.0.2.1.0: %s xmlids, %s relations, %s constraints handed to %s '
        '(queued %s, state %s)', xmlids, relations, constraints, BRIDGE, queued, state)
