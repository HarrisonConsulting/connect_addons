"""Background jobs whose rows a carrier callback may change at any moment.

A job reads what it needs, makes its slow request, and then stores the result
with ``write_result``. Only that write holds locks, and only for as long as the
write takes, so a callback never waits for a transcriber or a download, and a
collision repeats the write and not the request.
"""

import logging
import random
import time
import weakref
from contextlib import contextmanager

from psycopg2.extensions import TRANSACTION_STATUS_INERROR

from .concurrency import is_concurrency_error

_logger = logging.getLogger(__name__)

WRITE_TRIES = 8
# Longest wait, in seconds, before a refused write is tried again.
WRITE_WAIT = 2

_job_cursors = weakref.WeakSet()


@contextmanager
def job_transaction(env):
    """Within this block the job owns the transaction of ENV: ``write_result`` commits it."""
    _job_cursors.add(env.cr)
    try:
        yield
    finally:
        _job_cursors.discard(env.cr)


def in_job(env):
    """True within ``job_transaction``, where ``write_result`` commits."""
    return env.cr in _job_cursors


def end_failed_transaction(cr):
    """Roll back a transaction the database has refused, so CR can be used again."""
    if cr._cnx.get_transaction_status() == TRANSACTION_STATUS_INERROR:
        cr.rollback()


def write_result(env, write):
    """Call WRITE in a short transaction of its own, again when a concurrent write refuses it.

    WRITE reads the rows as they are now, so it can see what changed during the
    slow work, and it makes no outside request. Outside a job, WRITE runs in the
    caller's transaction and an error is the caller's.
    """
    cr = env.cr
    if not in_job(env):
        return write()
    commit = env['ir.cron']._commit_progress
    # What WRITE calls stays in this one transaction.
    _job_cursors.discard(cr)
    try:
        end_failed_transaction(cr)
        try:
            commit(0)
        except Exception:
            cr.rollback()
            raise
        for attempt in range(1, WRITE_TRIES + 1):
            try:
                result = write()
                commit(0)
                return result
            except Exception as error:
                cr.rollback()
                if attempt == WRITE_TRIES or not is_concurrency_error(error):
                    raise
                _logger.info('A job result met a concurrent write; storing it again (try %s)', attempt + 1)
                time.sleep(random.uniform(0, min(WRITE_WAIT, 0.1 * 2 ** attempt)))
    finally:
        _job_cursors.add(cr)


def run_item(env, work, failed):
    """Do one item of a job's batch. Returns True when WORK did not raise.

    An error is stored by FAILED(error) in a transaction of its own and goes no
    further, so the next item of the batch always runs.
    """
    try:
        work()
        write_result(env, lambda: None)
        return True
    except Exception as error:
        try:
            write_result(env, lambda: failed(error))
        except Exception as again:
            _logger.warning('A job item failed (%s) and its failure could not be stored (%s)',
                            type(error).__name__, type(again).__name__)
        return False
