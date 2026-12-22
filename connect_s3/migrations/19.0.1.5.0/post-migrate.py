# -*- coding: utf-8 -*-
"""Archiving no longer waits for silencing, and a rewrite never drops the S3 key.

Recordings the old gate held back from the archive, retired after five
failures, or stripped of their key start archiving again from the attachment
they still hold. Recordings whose key a failed refresh left behind are flagged
so the storage cron refreshes their object. Safe to run again.
"""
import logging

from odoo import SUPERUSER_ID, api

logger = logging.getLogger(__name__)

HELD_BY_GATE = "(storage_error LIKE 'Redaction pending%' OR storage_error = 'No S3 bucket configured')"
FAILED_REFRESH = "('ClientError', 'BotoCoreError', 'ValueError')"


def migrate(cr, version):
    if not version:
        return
    cr.execute("""
        UPDATE connect_recording
           SET storage_attempts = 0, storage_error = NULL
         WHERE {held}
     RETURNING id
    """.format(held=HELD_BY_GATE))
    released = [row[0] for row in cr.fetchall()]
    cr.execute("""
        SELECT count(*) FROM connect_recording WHERE {held}
    """.format(held=HELD_BY_GATE))
    assert not cr.fetchone()[0], 'A recording is still held by the old redaction gate'
    env = api.Environment(cr, SUPERUSER_ID, {})
    env['connect.recording'].browse(released)._queue_storage()
    cr.execute("""
        UPDATE connect_recording
           SET storage_pending = true
         WHERE s3_key IS NOT NULL AND s3_key <> ''
           AND storage_error IN {failed}
           AND NOT COALESCE(storage_pending, false)
    """.format(failed=FAILED_REFRESH))
    logger.info('Recordings released to archive again: %s; object refreshes queued: %s',
                len(released), cr.rowcount)
