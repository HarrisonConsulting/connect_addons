"""Retire the test calls, the bench and the daily account check: forward-only, idempotent and loud.

Every row a test call left goes, since the models and fields that described them leave with this
version. A number endpoint was only ever a test call's first phone, so it goes too. A browser seat is
approved again only by a person who makes it on purpose. A number or callflow that was set to leave a
message while that did nothing is set back, so no caller is sent to a message nobody has heard. The
tables of the retired models go here, because the update drops a column but never the table of a model
it no longer loads. Every retired column is still here now, and the update drops it once this has run.
"""
from odoo import SUPERUSER_ID, api
from odoo.exceptions import UserError
from odoo.tools.sql import column_exists, table_exists

CRONS = ('cron_close_bench_calls', 'cron_health_check')
RETIRED_TABLES = ('connect_apidaze_control', 'connect_apidaze_browser_report', 'connect_apidaze_health',
                  'connect_apidaze_secret')
RETIRED_XMLIDS = CRONS + tuple(name + '_ir_actions_server' for name in CRONS)


def _ids(cr, query):
    cr.execute(query)
    return [row[0] for row in cr.fetchall()]


def migrate(cr, version):
    if not version:
        return
    numbers = _ids(cr, "SELECT id FROM connect_apidaze_endpoint WHERE endpoint_type = 'number'")
    test_intents = set()
    for column, condition in (('qualification', 'qualification'), ('endpoint_type', "endpoint_type = 'number'")):
        if column_exists(cr, 'connect_apidaze_intent', column):
            test_intents.update(_ids(cr, 'SELECT id FROM connect_apidaze_intent WHERE %s' % condition))
    if numbers:
        cr.execute('SELECT id FROM connect_apidaze_intent WHERE endpoint_id = ANY(%s)', [numbers])
        test_intents.update(row[0] for row in cr.fetchall())
    test_intents = sorted(test_intents)

    for table in RETIRED_TABLES:
        cr.execute('DROP TABLE IF EXISTS %s' % table)
    if test_intents:
        for table, column in (('connect_apidaze_recording', 'intent_id'), ('connect_call', 'apidaze_intent_id'),
                              ('connect_channel', 'apidaze_intent_id')):
            if column_exists(cr, table, column):
                cr.execute('UPDATE %s SET %s = NULL WHERE %s = ANY(%%s)' % (table, column, column), [test_intents])
        cr.execute('DELETE FROM connect_apidaze_intent WHERE id = ANY(%s)', [test_intents])
    if numbers:
        cr.execute('UPDATE connect_apidaze_inbound SET endpoint_id = NULL WHERE endpoint_id = ANY(%s)', [numbers])
        cr.execute('DELETE FROM connect_apidaze_endpoint WHERE id = ANY(%s)', [numbers])
    cr.execute("UPDATE connect_apidaze_endpoint SET approved = FALSE WHERE endpoint_type = 'browser' AND approved")

    if column_exists(cr, 'connect_apidaze_number', 'voicemail'):
        cr.execute('UPDATE connect_apidaze_number SET voicemail = FALSE WHERE voicemail')
    if table_exists(cr, 'connect_apidaze_callflow_step'):
        cr.execute("DELETE FROM connect_apidaze_callflow_step WHERE kind = 'voicemail'")

    env = api.Environment(cr, SUPERUSER_ID, {})
    for name in CRONS:
        cron = env.ref('connect_apidaze.' + name, raise_if_not_found=False)
        if cron:
            action = cron.ir_actions_server_id
            try:
                cron.unlink()
            except UserError:
                raise UserError('The retired cron %s is running. Update again in a few minutes.' % name) from None
            action.unlink()
    cr.execute("DELETE FROM ir_model_data WHERE module = 'connect_apidaze' AND name = ANY(%s)", [list(RETIRED_XMLIDS)])

    cr.execute("SELECT 1 FROM connect_apidaze_endpoint WHERE endpoint_type = 'number' LIMIT 1")
    assert not cr.fetchone(), 'a number endpoint is left'
    cr.execute("SELECT 1 FROM connect_apidaze_endpoint WHERE endpoint_type = 'browser' AND approved LIMIT 1")
    assert not cr.fetchone(), 'an approved browser seat is left'
    if column_exists(cr, 'connect_apidaze_intent', 'qualification'):
        cr.execute('SELECT 1 FROM connect_apidaze_intent WHERE qualification LIMIT 1')
        assert not cr.fetchone(), 'a test call is left'
    cr.execute("SELECT 1 FROM ir_model_data WHERE module = 'connect_apidaze' AND name = ANY(%s)", [list(RETIRED_XMLIDS)])
    assert not cr.fetchone(), 'a retired cron is left'
    if column_exists(cr, 'connect_apidaze_number', 'voicemail'):
        cr.execute('SELECT 1 FROM connect_apidaze_number WHERE voicemail LIMIT 1')
        assert not cr.fetchone(), 'a number still leaves a message'
    if table_exists(cr, 'connect_apidaze_callflow_step'):
        cr.execute("SELECT 1 FROM connect_apidaze_callflow_step WHERE kind = 'voicemail' LIMIT 1")
        assert not cr.fetchone(), 'a callflow step still leaves a message'
    for table in RETIRED_TABLES:
        assert not table_exists(cr, table), '%s is left' % table
