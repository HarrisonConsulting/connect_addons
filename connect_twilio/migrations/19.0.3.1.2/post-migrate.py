"""Queue health reads cron runs, so the stored heartbeat parameter goes."""


def migrate(cr, version):
    cr.execute(
        "DELETE FROM ir_config_parameter WHERE key = 'connect.queue.idle_session_reconciler_last_run'")
