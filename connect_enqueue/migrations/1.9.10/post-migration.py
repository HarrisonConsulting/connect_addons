# -*- coding: utf-8 -*-
def migrate(cr, version):
    """Raise the EWT staleness threshold on existing queues to 240s.

    Rows created under the old 60s/90s defaults fired false-positive
    ``ewt_stale`` / ``health_fail`` warnings on normal shared-worker cron
    jitter (100-150s inter-tick gaps on odoo.sh). 240s = 4x the 60s cadence;
    genuine cron death is still caught at four missed minutes. Rows an operator
    deliberately set to some other value are left untouched.
    """
    cr.execute(
        """
        UPDATE connect_queue
           SET ewt_stale_threshold_seconds = 240
         WHERE ewt_stale_threshold_seconds IN (60, 90)
        """
    )
