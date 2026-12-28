"""S3 archival wakes when a recording is queued and keeps a slower safety sweep.

The cron records live in noupdate data, so an installed database takes the new
interval here. An interval an administrator changed stays as it is.
"""

INTERVALS = {
    # xmlid name: ((old number, old type), (new number, new type))
    'cron_store_recordings': ((1, 'minutes'), (15, 'minutes')),
}


def migrate(cr, version):
    for name, ((old_n, old_t), (new_n, new_t)) in INTERVALS.items():
        cr.execute("""
            UPDATE ir_cron c
               SET interval_number = %s, interval_type = %s
              FROM ir_model_data d
             WHERE d.module = %s AND d.name = %s AND d.model = 'ir.cron' AND d.res_id = c.id
               AND c.interval_number = %s AND c.interval_type = %s
        """, [new_n, new_t, 'connect_s3', name, old_n, old_t])
