"""Crons that wake on their work keep a slower safety sweep, and queue health
reads cron runs, so the stored heartbeat parameters go.

The cron records live in noupdate data, so an installed database takes the new
interval here. An interval an administrator changed stays as it is.
"""

INTERVALS = {
    # xmlid name: ((old number, old type), (new number, new type))
    'cron_contact_seal_ledger': ((1, 'minutes'), (5, 'minutes')),
    'cron_redact_recordings': ((1, 'minutes'), (15, 'minutes')),
    'cron_transcribe_recordings': ((2, 'minutes'), (10, 'minutes')),
    'cron_delete_provider_recordings': ((5, 'minutes'), (15, 'minutes')),
    'cron_archive_message_media': ((5, 'minutes'), (15, 'minutes')),
}

HEARTBEAT_KEYS = (
    'connect.queue.reservation_reconciler_last_run',
    'connect.queue.activity_reconciler_last_run',
    'connect.queue.metrics_writer_last_run',
    'connect.queue.pending_sweep_last_run',
    'connect.queue.health_check_last_run',
    'connect.queue.aging_cron_last_run',
    'connect.queue.ewt_cron_last_run',
    'connect.queue.sl_alert_cron_last_run',
)


def migrate(cr, version):
    cr.execute('DELETE FROM ir_config_parameter WHERE key IN %s', [HEARTBEAT_KEYS])
    for name, ((old_n, old_t), (new_n, new_t)) in INTERVALS.items():
        cr.execute("""
            UPDATE ir_cron c
               SET interval_number = %s, interval_type = %s
              FROM ir_model_data d
             WHERE d.module = %s AND d.name = %s AND d.model = 'ir.cron' AND d.res_id = c.id
               AND c.interval_number = %s AND c.interval_type = %s
        """, [new_n, new_t, 'connect', name, old_n, old_t])
