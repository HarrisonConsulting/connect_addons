"""Crons that wake on their work keep a slower safety sweep, and queue health
reads cron runs, so the stored heartbeat parameter goes.

The cron records live in noupdate data, so an installed database takes the new
interval here. An interval an administrator changed stays as it is.
"""

INTERVALS = {
    # xmlid name: ((old number, old type), (new number, new type))
    'twilio_message_reconcile': ((1, 'minutes'), (15, 'minutes')),
    'twilio_message_download': ((1, 'minutes'), (15, 'minutes')),
    'ir_cron_twilio_live_sessions': ((1, 'minutes'), (5, 'minutes')),
    'twilio_compare_stream_events': ((5, 'minutes'), (15, 'minutes')),
    'fetch_call_prices': ((5, 'minutes'), (1, 'hours')),
}


def migrate(cr, version):
    for name, ((old_n, old_t), (new_n, new_t)) in INTERVALS.items():
        cr.execute("""
            UPDATE ir_cron c
               SET interval_number = %s, interval_type = %s
              FROM ir_model_data d
             WHERE d.module = %s AND d.name = %s AND d.model = 'ir.cron' AND d.res_id = c.id
               AND c.interval_number = %s AND c.interval_type = %s
        """, [new_n, new_t, 'connect_twilio', name, old_n, old_t])
    cr.execute(
        "DELETE FROM ir_config_parameter WHERE key = 'connect.queue.idle_session_reconciler_last_run'")
