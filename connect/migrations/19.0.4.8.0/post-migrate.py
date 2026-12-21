"""Move redaction from a gate to a state.

A recording on a call with a pause or stop mark becomes pending, so the
redaction cron silences it again: no stored record proves which marks an
earlier pass applied, and silencing twice gives the same bytes. Carrier
deletes the old gate held are released; they queue again when their recording
reaches silenced. Safe to run again.
"""

import logging

_logger = logging.getLogger(__name__)

MARKED_CALLS = """
    SELECT m.call FROM connect_recording_mark m
     WHERE m.kind IN ('pause', 'stop') AND m.call IS NOT NULL
"""


def migrate(cr, version):
    if not version:
        return
    cr.execute("""
        UPDATE connect_recording r
           SET redaction_state = 'pending',
               redaction_pending_since = now() AT TIME ZONE 'UTC',
               redaction_next_at = now() AT TIME ZONE 'UTC',
               redaction_attempts = 0
         WHERE r.call IN ({marked})
           AND r.redaction_state = 'none'
    """.format(marked=MARKED_CALLS))
    marked = cr.rowcount
    cr.execute("""
        UPDATE connect_recording
           SET provider_delete_attempts = 0,
               provider_delete_error = NULL,
               provider_delete_pending = false
         WHERE provider_delete_error LIKE 'Pause and stop marks%'
    """)
    released = cr.rowcount
    cr.execute("""
        SELECT count(*) FROM connect_recording
         WHERE provider_delete_error LIKE 'Pause and stop marks%'
    """)
    assert not cr.fetchone()[0], 'A carrier delete is still held by the old redaction gate'
    _logger.info('Recordings moved to pending silencing: %s; carrier deletes released: %s',
                 marked, released)
