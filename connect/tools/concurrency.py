"""Retrying the unit of work on a transient concurrency error."""

import logging

import psycopg2

from odoo.service.model import (
    PG_CONCURRENCY_ERRORS_TO_RETRY,
    PG_CONCURRENCY_EXCEPTIONS_TO_RETRY,
)


_logger = logging.getLogger(__name__)


def is_concurrency_error(exc):
    """True when EXC, or an error behind it, is a transient concurrency error."""
    cause = exc
    seen = set()
    while cause is not None and id(cause) not in seen:
        if (isinstance(cause, PG_CONCURRENCY_EXCEPTIONS_TO_RETRY)
                or (isinstance(cause, psycopg2.OperationalError)
                    and cause.pgcode in PG_CONCURRENCY_ERRORS_TO_RETRY)):
            return True
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    return False


def reraise_if_concurrency_retry(exc):
    """Re-raise transient transaction-serialization errors so the framework
    can auto-retry the unit of work.

    Both queue_job (OCA) and Odoo's HTTP dispatcher (``service.model.retrying``)
    automatically retry a job/request that raises a ``psycopg2.OperationalError``
    whose pgcode is a transient concurrency error — serialization_failure
    (40001), deadlock_detected (40P01) or lock_not_available (55P03). A broad
    ``except Exception`` that logs-and-swallows such an error DEFEATS that retry.
    Worse: because ``_FlushingSavepoint`` flushes the cursor BEFORE it issues
    its ``SAVEPOINT`` (odoo/sql_db.py), a swallowed serialization failure usually
    leaves the transaction aborted, so the next ORM read re-raises it as a
    NON-retryable ``InFailedSqlTransaction`` (25P02) and the whole unit fails.

    Call this as the FIRST statement of any broad ``except`` that wraps ORM work
    in queue-job / cron / webhook context: it re-raises the original exception
    (traceback preserved) when it is a retryable concurrency error — walking the
    ``__cause__`` / ``__context__`` chain so a wrapped error is still caught —
    and returns normally otherwise, leaving the caller free to log-and-swallow
    genuine failures.

    Matching is by exception CLASS first, mirroring Odoo core
    (``service/model.py`` ``retrying()`` tests
    ``isinstance(exc, PG_CONCURRENCY_EXCEPTIONS_TO_RETRY)`` before it ever looks
    at a pgcode). ``psycopg2.Error.pgcode`` is a READ-ONLY attribute populated
    from the live cursor, so a concurrency exception that is re-created rather
    than raised by the driver carries ``pgcode = None``. Matching on pgcode alone
    silently failed to re-raise those, which is the precise bug this helper
    exists to prevent. The pgcode test is kept as a second arm so an exotic
    ``OperationalError`` carrying a concurrency pgcode but not one of the three
    classes is still caught; the two arms together are a strict superset of the
    old behaviour, so this can only ever re-raise more, never less.
    """
    if is_concurrency_error(exc):
        raise exc
