"""Retire the Oduist licence: its model, screens, parameters and module fields.

The module update's orphan cleanup runs after every migration script, so this
script removes the retired records itself and then proves nothing is left.
`connect.instance_uid` stays: the webhook path and the settings form read it.
Safe to run again.
"""

import logging

_logger = logging.getLogger(__name__)

LICENSE_MODEL = 'oduist.license'
LICENSE_TABLE = 'oduist_license'
RETIRED_PARAMETERS = (
    'oduist_license_server',
    'oduist_license.public_key',
    'connect.installation_date',
)
RETIRED_MODULE_FIELDS = (
    'oduist_license_status',
    'oduist_module_purchased',
    'oduist_module_price',
    'oduist_module_show_price',
)
RETIRED_XMLIDS = {
    'ir.ui.menu': ('license_menu',),
    'ir.actions.server': ('oduist_license_action',),
    'ir.ui.view': ('oduist_license_form',),
    'ir.model.access': ('oduist_license_admin',),
    'ir.config_parameter': ('oduist_license_server',),
}


def _delete_by_xmlid(cr, model, table, names):
    cr.execute(
        """
        DELETE FROM ir_model_data
         WHERE module = 'connect' AND model = %s AND name IN %s
     RETURNING res_id
        """,
        [model, tuple(names)],
    )
    res_ids = [row[0] for row in cr.fetchall()]
    if res_ids:
        cr.execute('DELETE FROM "%s" WHERE id IN %%s' % table, [tuple(res_ids)])


def migrate(cr, version):
    if not version:
        return
    _delete_by_xmlid(cr, 'ir.ui.menu', 'ir_ui_menu', RETIRED_XMLIDS['ir.ui.menu'])
    _delete_by_xmlid(cr, 'ir.actions.server', 'ir_act_server', RETIRED_XMLIDS['ir.actions.server'])
    _delete_by_xmlid(cr, 'ir.ui.view', 'ir_ui_view', RETIRED_XMLIDS['ir.ui.view'])
    _delete_by_xmlid(cr, 'ir.model.access', 'ir_model_access', RETIRED_XMLIDS['ir.model.access'])
    cr.execute(
        'DELETE FROM ir_config_parameter WHERE key IN %s', [RETIRED_PARAMETERS])
    cr.execute(
        """
        DELETE FROM ir_model_data
         WHERE module = 'connect' AND model = 'ir.config_parameter'
           AND name IN %s
        """,
        [RETIRED_XMLIDS['ir.config_parameter']],
    )

    cr.execute(
        'DELETE FROM ir_model_fields WHERE model = %s AND name IN %s',
        ['ir.module.module', RETIRED_MODULE_FIELDS],
    )
    for name in RETIRED_MODULE_FIELDS:
        cr.execute('ALTER TABLE ir_module_module DROP COLUMN IF EXISTS "%s"' % name)

    cr.execute('DELETE FROM ir_model WHERE model = %s', [LICENSE_MODEL])
    cr.execute('DROP TABLE IF EXISTS "%s" CASCADE' % LICENSE_TABLE)
    cr.execute(
        """
        DELETE FROM ir_model_data d
         WHERE d.module = 'connect'
           AND ((d.model = 'ir.model'
                 AND NOT EXISTS (SELECT 1 FROM ir_model m WHERE m.id = d.res_id))
             OR (d.model = 'ir.model.fields'
                 AND NOT EXISTS (SELECT 1 FROM ir_model_fields f WHERE f.id = d.res_id)))
        """
    )

    _assert_retired(cr)
    _logger.info('Oduist licence records and parameters retired')


def _assert_retired(cr):
    """Fail the update while any retired record is left behind."""
    cr.execute('SELECT 1 FROM ir_model WHERE model = %s', [LICENSE_MODEL])
    assert not cr.rowcount, 'ir_model still holds %s' % LICENSE_MODEL
    cr.execute('SELECT to_regclass(%s)', [LICENSE_TABLE])
    assert cr.fetchone()[0] is None, 'table %s still exists' % LICENSE_TABLE
    cr.execute('SELECT 1 FROM ir_config_parameter WHERE key IN %s', [RETIRED_PARAMETERS])
    assert not cr.rowcount, 'a retired licence parameter is still stored'
    for model, names in RETIRED_XMLIDS.items():
        cr.execute(
            "SELECT 1 FROM ir_model_data WHERE module = 'connect' AND model = %s AND name IN %s",
            [model, names],
        )
        assert not cr.rowcount, 'xmlid %s still exists for %s' % (names, model)
    cr.execute(
        "SELECT 1 FROM ir_model_data WHERE module = 'connect' AND name LIKE %s",
        ['%oduist_license%'])
    assert not cr.rowcount, 'an oduist_license xmlid is still registered'
    cr.execute(
        'SELECT 1 FROM ir_model_fields WHERE model = %s AND name IN %s',
        ['ir.module.module', RETIRED_MODULE_FIELDS],
    )
    assert not cr.rowcount, 'a retired ir.module.module field is still registered'
