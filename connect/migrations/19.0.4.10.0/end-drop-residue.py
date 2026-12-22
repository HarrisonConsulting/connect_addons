"""Drop the tables of retired Connect modules that no loaded model owns.

connect_byoc, connect_ai and four old wizards left these behind when they
were uninstalled. Their rows are seed data the modules load again if they
are ever installed, or nothing at all. This runs at the end stage so every
module's models are in the registry: a table that any loaded model or
many2many field still uses is left alone. A table holding anything but its
seed rows stays and is named in a warning, and so does a table that a
staying table points at. Names are exact, the order drops each table before
what it points at, and DROP has no CASCADE. Safe to run again.
"""
import logging
from xml.etree import ElementTree

from odoo import SUPERUSER_ID, api
from odoo.tools.misc import file_path

_logger = logging.getLogger(__name__)

# (table, the most rows it may hold)
RESIDUE = (
    ('connect_outgoing_rule', 2),
    ('connect_byoc', 0),
    ('connect_query_connect_query_source_rel', 0),
    ('connect_query', 0),
    ('connect_query_prompt', 50),
    ('connect_add_credits_wizard', 0),
    ('connect_cancel_subscription_wizard', 0),
    ('connect_originate_to_wizard', 0),
    ('connect_settings_migrate_wizard', 0),
    ('connect_call_transfer_rel', 0),
    ('connect_audio_connect_twiml_rel', 0),
    ('connect_queue_connect_user_rel', 0),
)
# The one row connect_byoc's data file loads, the only content connect_outgoing_rule may hold.
SEED_RULE = ('All destinations', '+')
# The prompts connect_ai's data file loads, the only content connect_query_prompt may hold.
SEED_PROMPTS = 'connect_ai/data/query_prompt.xml'
XMLID = ('connect', 'a_z_rule', 'connect.outgoing_rule')


def _owned_tables(env):
    """Every table a loaded model or a stored many2many field of one uses."""
    tables = set()
    for model in env.registry.values():
        if model._abstract:
            continue
        tables.add(model._table)
        for field in model._fields.values():
            if field.type == 'many2many' and field.store and field.relation:
                tables.add(field.relation)
    return tables


def _exists(cr, table):
    cr.execute("SELECT to_regclass(%s) IS NOT NULL", ['"%s"' % table])
    return cr.fetchone()[0]


def _text(*values):
    return tuple((value or '').strip() for value in values)


def _seed_prompts():
    """(name, content) of every prompt in connect_ai's data file, or None when the file is absent."""
    try:
        path = file_path(SEED_PROMPTS)
    except FileNotFoundError:
        return None
    seeds = set()
    for record in ElementTree.parse(path).iter('record'):
        values = {field.get('name'): field.text for field in record.iter('field')}
        seeds.add(_text(values.get('name'), values.get('content')))
    return seeds


def _foreign_content(cr, table):
    """Rows of a seeded table that its seed does not account for, or None when it holds only seed rows."""
    if table == 'connect_outgoing_rule':
        cr.execute('SELECT DISTINCT name, pattern FROM connect_outgoing_rule')
        found = set(cr.fetchall()) - {SEED_RULE}
    elif table == 'connect_query_prompt':
        seeds = _seed_prompts()
        if seeds is None:
            return 'the seed file %s to compare against is absent' % SEED_PROMPTS
        cr.execute('SELECT DISTINCT name, content FROM connect_query_prompt')
        found = {_text(name, content) for name, content in cr.fetchall()} - seeds
    else:
        return None
    return sorted(found) or None


def _keep(table, why):
    _logger.warning('connect residue: %s stays for a person to read: %s', table, why)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    owned = _owned_tables(env)
    doomed, counts = [], {}
    for table, most in RESIDUE:
        if not _exists(cr, table):
            continue
        if table in owned:
            _logger.info('connect residue: %s belongs to a loaded model and stays', table)
            continue
        cr.execute('SELECT count(*) FROM "%s"' % table)
        count = cr.fetchone()[0]
        if count > most:
            _keep(table, 'it holds %s rows, more than the %s seed rows allowed' % (count, most))
            continue
        foreign = _foreign_content(cr, table) if count else None
        if foreign:
            _keep(table, 'it holds rows other than the seed: %s' % (foreign,))
            continue
        doomed.append(table)
        counts[table] = count
    while doomed:
        cr.execute("SELECT src.relname, dst.relname FROM pg_constraint con"
                   " JOIN pg_class src ON src.oid = con.conrelid"
                   " JOIN pg_class dst ON dst.oid = con.confrelid"
                   " WHERE con.contype = 'f' AND dst.relname IN %s AND src.relname NOT IN %s",
                   [tuple(doomed), tuple(doomed)])
        held = {}
        for src, dst in cr.fetchall():
            held.setdefault(dst, src)
        if not held:
            break
        for table, src in sorted(held.items()):
            _keep(table, '%s points at it and stays' % src)
        doomed = [table for table in doomed if table not in held]
    constraints = []
    if doomed:
        cr.execute("SELECT con.conname FROM pg_constraint con JOIN pg_class src ON src.oid = con.conrelid"
                   " WHERE src.relname IN %s", [tuple(doomed)])
        constraints = [name for (name,) in cr.fetchall()]
    for table in doomed:
        cr.execute('DROP TABLE "%s"' % table)
    if constraints:
        cr.execute("DELETE FROM ir_model_constraint WHERE name IN %s"
                   " AND name NOT IN (SELECT conname FROM pg_constraint)", [tuple(constraints)])
    if doomed:
        cr.execute("DELETE FROM ir_model_relation WHERE name IN %s", [tuple(doomed)])
    xmlids = 0
    module, name, model = XMLID
    if model not in env.registry and not _exists(cr, 'connect_outgoing_rule'):
        cr.execute("DELETE FROM ir_model_data WHERE module = %s AND name = %s AND model = %s",
                   [module, name, model])
        xmlids = cr.rowcount
        if xmlids > 1:
            raise AssertionError('connect residue: %s.%s matched %s rows' % (module, name, xmlids))
    rows = sum(counts[table] for table in doomed)
    _logger.info('connect residue: dropped %s tables (%s rows), %s xmlid', len(doomed), rows, xmlids)
