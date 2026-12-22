"""Keep the script route's bearer and query, and every credential, out of the lines Odoo logs. Pure.

Two kinds of line are sensitive.

- A line naming the script route. Odoo's request handler logs the whole request line, query string
  included, and for the script route that holds the bearer in the path, and the session id, the
  per-call nonce and the caller's number in the query. `redact` keeps the route and the plan's id and
  drops the rest. The exception of such a line is dropped, and the route in any other exception's
  text is rewritten the same way.
- A line that may hold a credential: a phone service request (its address carries the key in the path
  and the secret in `api_secret`), a query naming a credential parameter
  (`connect.apidaze.<identity>.api_key`, `.secret`, or the retired `.api_secret`), and a query that
  writes `ir_config_parameter`, whose values the query names without the key. Such a line is replaced
  whole by `SENSITIVE`, its exception and stack included, because the value can sit anywhere in it.

`install` puts one `Redact` on each logger in `LOGGERS`. A logger's filter does not reach records
that propagate from a child logger, so each emitting logger is named.

This cannot reach a front proxy, a CDN or WAF, an APM, or the phone service's own logs. Those
can still hold the full URL, and only their own settings change that.
"""
import logging
import re

ROUTE = '/connect_apidaze/xml/'
REDACTED = '<redacted>'
SENSITIVE = 'APIdaze sensitive request [redacted]'
# The route, an id, then optionally a bearer and a query. Anything that is not a plain id after
# the route is hidden too, because a bearer pasted in the wrong place is still a bearer.
_PATH = re.compile(r"/connect_apidaze/xml/([^/\s?#\"']*)(?:/[^\s?#\"']*)?(?:\?[^\s\"']*)?")
_CREDENTIAL = re.compile(
    r"api_secret"
    r"|connect\.apidaze\.[^\s'\"]*\.(?:api_key|secret)\b"
    r"|\b(?:INSERT\s+INTO|UPDATE)\s+\"?ir_config_parameter\b",
    re.IGNORECASE)
# urllib3 2 writes a warning naming the whole request address on `urllib3.connection` when an
# answer's headers do not parse, and urllib3 1.26 writes it on `urllib3.connectionpool`.
LOGGERS = ('werkzeug', 'odoo.http', 'odoo.sql_db', 'urllib3.connection',
           'urllib3.connectionpool', 'requests.packages.urllib3.connectionpool')
_MARK = 'connect_apidaze_log_redaction'


def _hide(match):
    ident = match.group(1)
    return '%s%s/%s' % (ROUTE, ident if ident.isdigit() and len(ident) <= 12 else REDACTED, REDACTED)


def redact(text):
    """TEXT with every script-route path rewritten to /connect_apidaze/xml/<id>/<redacted>."""
    return _PATH.sub(_hide, text) if isinstance(text, str) and ROUTE in text else text


def holds_credential(text):
    """Whether TEXT is a line that may carry a credential's value."""
    return isinstance(text, str) and bool(_CREDENTIAL.search(text))


class Redact(logging.Filter):
    """Blanks a credential line whole and rewrites the script route in any other. Never drops a record."""

    def filter(self, record):
        text = _finished(record)
        trace = _exception_text(record)
        if holds_credential(text) or holds_credential(trace) or holds_credential(record.stack_info):
            record.msg, record.args = SENSITIVE, ()
            record.exc_info = record.exc_text = record.stack_info = None
            return True
        record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: redact(arg) for key, arg in record.args.items()}
        # An argument that is not text may still print the path, so look at the finished line.
        finished = _finished(record)
        if ROUTE in finished and redact(finished) != finished:
            record.msg, record.args = redact(finished), ()
        if ROUTE in text:
            # The exception of a request to the route may hold what the request carried.
            record.exc_info = record.exc_text = record.stack_info = None
        elif trace and ROUTE in trace:
            record.exc_info, record.exc_text = None, redact(trace)
        if isinstance(record.stack_info, str):
            record.stack_info = redact(record.stack_info)
        return True


def _finished(record):
    """The line as a handler would print it. When it cannot be built, a handler prints the
    message and the arguments apart, so both are looked at."""
    try:
        return record.getMessage()
    except Exception:
        return '%s %r' % (record.msg, record.args)


def _exception_text(record):
    """The exception's text as a handler would print it, or None."""
    if record.exc_info:
        return logging.Formatter().formatException(record.exc_info)
    return record.exc_text


setattr(Redact, _MARK, True)


def install():
    """Add one Redact to each logger in LOGGERS. Safe to call again."""
    for name in LOGGERS:
        logger = logging.getLogger(name)
        if not any(getattr(item, _MARK, False) for item in logger.filters):
            logger.addFilter(Redact())
