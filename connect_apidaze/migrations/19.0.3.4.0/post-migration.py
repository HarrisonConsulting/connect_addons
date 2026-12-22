"""Retire the plain-text copies of the credentials: forward-only, idempotent, one transaction, loud.

Two copies outlive the move of the key and secret to `connect.apidaze.<customer_identity>.api_key`
and `.secret`: the `api_key` column of `connect_apidaze_config`, and the
`connect.apidaze.<64 hex>.api_secret` parameter rows of the per-seat secret. Neither is read.

A copy whose plan already holds that credential is dropped. A copy whose plan holds none is first
stored the way Settings stores it (`Configuration._store_credentials`), so the only copy is never
lost. A secret row belongs to a plan when the database has one plan; with several, it is dropped
only when its value equals a plan's saved secret, and otherwise the update stops. On a neutralized
copy nothing is stored, because what it holds is a placeholder. No value is logged. The column goes
last, with the constraint that made it unique.
"""
import logging
import re

from odoo import SUPERUSER_ID, api
from odoo.exceptions import UserError
from odoo.tools.sql import column_exists

from odoo.addons.connect_apidaze.tools import words
from odoo.addons.connect_apidaze.tools.parameters import API_KEY, SECRET, parameter_key

_logger = logging.getLogger(__name__)
LEGACY_SECRET = r'^connect\.apidaze\.[0-9a-f]{64}\.api_secret$'


def _retire_keys(env, neutralized):
    """Empty the api_key column, storing a value first on a plan that holds no API key."""
    cr = env.cr
    if not column_exists(cr, 'connect_apidaze_config', 'api_key'):
        return 0, env['connect.apidaze.config']
    # The oldest schema made the column NOT NULL. Emptying it before the drop keeps the value out of
    # the live row, which a dropped column alone leaves on disk.
    cr.execute('ALTER TABLE connect_apidaze_config ALTER COLUMN api_key DROP NOT NULL')
    cr.execute("SELECT id, api_key FROM connect_apidaze_config WHERE COALESCE(api_key, '') != '' ORDER BY id")
    rows = cr.fetchall()
    held = env['connect.apidaze.config']
    for config_id, value in rows:
        config = env['connect.apidaze.config'].browse(config_id)
        if not neutralized:
            if API_KEY not in config._credentials_set():
                config._store_credentials(api_key=value)
                env.flush_all()
            held |= config
        cr.execute('UPDATE connect_apidaze_config SET api_key = NULL WHERE id = %s', [config_id])
    return len(rows), held


def _retire_secrets(env, configs, neutralized):
    """Drop every older secret row, storing its value first on the one plan of CONFIGS that holds none."""
    cr = env.cr
    parameters = env['ir.config_parameter'].sudo()
    cr.execute('SELECT id, key, value FROM ir_config_parameter WHERE key ~ %s ORDER BY id', [LEGACY_SECRET])
    rows = cr.fetchall()
    held = env['connect.apidaze.config']
    for row_id, key, value in rows:
        if value and not neutralized:
            if len(configs) == 1:
                if SECRET not in configs._credentials_set():
                    configs._store_credentials(secret=value)
                    env.flush_all()
                held |= configs
            elif value not in {parameters.get_param(parameter_key(config.customer_identity, SECRET))
                               for config in configs}:
                raise UserError(words.RETIRED_SECRET_KEPT % {'ending': key.split('.')[2][-4:]})
        cr.execute('DELETE FROM ir_config_parameter WHERE id = %s', [row_id])
    if rows:
        env.registry.clear_cache('stable')
    return len(rows), held


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    neutralized = bool(env['ir.config_parameter'].sudo().get_param('database.is_neutralized'))
    configs = env['connect.apidaze.config'].search([], order='id')
    secrets, secret_held = _retire_secrets(env, configs, neutralized)
    keys, key_held = _retire_keys(env, neutralized)
    cr.execute('ALTER TABLE connect_apidaze_config DROP COLUMN IF EXISTS api_key CASCADE')

    cr.execute('SELECT 1 FROM ir_config_parameter WHERE key ~ %s LIMIT 1', [LEGACY_SECRET])
    assert not cr.fetchone(), 'a retired secret row is left'
    assert not column_exists(cr, 'connect_apidaze_config', 'api_key'), 'the retired api_key column is left'
    for config in key_held:
        assert API_KEY in config._credentials_set(), 'plan %s lost its API key' % config.id
    for config in secret_held:
        assert SECRET in config._credentials_set(), 'plan %s lost its secret' % config.id
    _logger.info('Retired %s stored API key copies and %s older secret rows.', keys, secrets)
