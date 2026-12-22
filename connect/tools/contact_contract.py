"""The contact gate's contract.

Every outbound text and call that reaches the gate is described by a
``ContactRequest`` and decided by ``connect.contact.gate``. This module holds
the vocabulary the gate and its adapters share: categories, channels, the
ordered deny classes, the extensible code register, the honour-map row shape,
the server-side request context and ``ContactRefused``.

A class is either enforced or observed for a company. An observed refusal is
recorded with ``would_verdict`` and the contact goes ahead.
"""
import contextlib
import contextvars
import dataclasses
import hashlib
import hmac
import json
import logging

import phonenumbers

from odoo.exceptions import UserError
from odoo.tools import config

_logger = logging.getLogger(__name__)

CATEGORIES = (
    'transactional', 'marketing', 'collections', 'revocation_confirmation',
    'emergency',
)
DEFAULT_CATEGORY = 'marketing'
CHANNELS = ('sms', 'mms', 'whatsapp', 'call', 'ai_voice')
TEXT_CHANNELS = ('sms', 'mms')

# The gate runs its stages in this order. Each stage belongs to the class of
# the same name.
STAGES = (
    'safety', 'fcc_revocation', 'revocation_reach', 'coverage', 'sender',
    'category', 'consent', 'dnc_scrub', 'schedule', 'caps', 'voice', 'agent',
    'campaign', 'content',
)
# A company with no enforcement row for these classes enforces them.
ENFORCED_BY_DEFAULT = frozenset({'safety', 'fcc_revocation'})
# Stages that decide only an ``ai_voice`` request, and always enforce it: an
# AI call has no observe-only state.
AI_STAGES = ('consent', 'schedule', 'agent')
# The consent kinds that admit each category of AI call. Marketing needs
# marketing consent; every other category takes either kind.
CONSENT_KINDS = ('informational', 'marketing')

PATHS = ('wrapper', 'fallback', 'dial_guard', 'operation')

COMMITMENT_KEY_PARAM = 'connect.contact_commitment_key'
ADMISSION_KEY_PARAM = 'connect.contact_admission_key'
KILL_SWITCH_PARAM = 'connect.contact_kill_switch'
NEUTRALIZED_PARAM = 'database.is_neutralized'

LOCK_TIMEOUT = '200ms'
STATEMENT_TIMEOUT = '2000ms'


# ---------------------------------------------------------------------------
# Codes
# ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Code:
    """One refusal reason. ``deny_class`` is None for a fault, which takes the
    class of the stage that raised it."""
    name: str
    verdict: str
    final: bool
    deny_class: str | None
    fix_owner: str
    help: str


_CODES: dict[str, Code] = {}


def register_codes(module, *codes):
    """Register codes at import. A code registered twice must be identical."""
    for item in codes:
        if item.verdict not in ('deny', 'defer'):
            raise ValueError('%s: verdict %r' % (item.name, item.verdict))
        if item.deny_class is not None and item.deny_class not in STAGES:
            raise ValueError('%s: class %r' % (item.name, item.deny_class))
        known = _CODES.get(item.name)
        if known and known != item:
            raise ValueError('%s registers %s differently' % (module, item.name))
        _CODES[item.name] = item


def get_code(name):
    return _CODES.get(name)


def _codes(rows):
    return [Code(*row) for row in rows]


register_codes('connect', *_codes([
    ('kill_switch', 'deny', False, 'safety', 'admin',
     'Contact is switched off for this database. An admin clears the kill switch.'),
    ('database_neutralized', 'deny', True, 'safety', 'none',
     'This database is a neutralized copy and makes no contact.'),
    ('recipient_opted_out', 'deny', True, 'fcc_revocation', 'recipient',
     'The recipient opted out of this sender. They can text START to it to opt back in.'),
    ('dnc_listed', 'deny', True, 'fcc_revocation', 'recipient',
     'The number is on the company do-not-contact list.'),
    ('confirmation_window_passed', 'deny', True, 'fcc_revocation', 'none',
     'The five minutes for a revocation confirmation have passed.'),
    ('revocation_reach', 'deny', False, 'revocation_reach', 'admin',
     'The recipient revoked contact elsewhere. An admin decides when that reach is enforced.'),
    ('revocation_pending_review', 'deny', False, 'revocation_reach', 'admin',
     'A revocation is waiting for review.'),
    ('no_gate_for_provider', 'deny', True, 'coverage', 'adapter',
     'This provider does not pass its contacts through the gate yet.'),
    ('token_mismatch', 'deny', True, 'coverage', 'adapter',
     'The carrier request names a different destination from the one admitted.'),
    ('twiml_unparsed', 'deny', False, 'coverage', 'adapter',
     'The call instructions could not be read for their destinations.'),
    ('invalid_category', 'deny', True, 'category', 'caller',
     'The caller named a category outside the list.'),
    ('destination_invalid', 'deny', True, 'content', 'caller',
     'The destination is not a dialable number.'),
    ('consent_missing', 'deny', False, 'consent', 'caller',
     'No recorded consent to an AI call covers this person and number. Record their consent first.'),
    ('consent_revoked', 'deny', False, 'consent', 'recipient',
     'The person withdrew consent, opted out or is on the do-not-call list since consenting.'),
    ('consent_kind', 'deny', False, 'consent', 'caller',
     'The recorded consent is informational and this is a marketing call.'),
    ('schedule_window', 'deny', False, 'schedule', 'caller',
     "It is outside the company's AI calling hours where the person is."),
    ('schedule_tz_unknown', 'deny', False, 'schedule', 'caller',
     "The person's time zone is unknown. Set the time zone on the contact."),
    ('agent_provider_dial', 'deny', True, 'agent', 'adapter',
     'The voice agent provider would dial this call itself, so the AI disclosure '
     'cannot be guaranteed to play first.'),
    ('ledger_unavailable', 'deny', False, None, 'ops',
     'The contact ledger could not be read.'),
    ('ledger_integrity', 'deny', False, None, 'ops',
     'A ledger key is missing, so a revocation cannot be matched.'),
    ('gate_error', 'deny', False, None, 'ops',
     'A gate stage failed. Ops reads the logged error.'),
]))


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class ContactRequest:
    """One contact the gate decides. ``e164`` is empty when ``to`` does not
    normalize; ``sender`` is our own line in E.164, when known."""
    company_id: int
    origin_key: str
    channel: str
    to: str
    e164: str
    path: str
    category: str = DEFAULT_CATEGORY
    category_source: str = 'default'
    sender: str = ''
    actor_uid: int = 0
    res_model: str = ''
    res_id: int = 0
    detail: tuple = ()
    # ``(where, error)`` for each read that failed while the request was built.
    faults: tuple = ()

    def detail_dict(self):
        return dict(self.detail)


@dataclasses.dataclass(frozen=True)
class Hit:
    """A stage's finding: a code plus what it saw."""
    code: str
    detail: tuple = ()


@dataclasses.dataclass(frozen=True)
class HonourRow:
    """A revocation the path's provider already honours.

    ``reader(env, request, subject)`` returns the honoured hit's detail dict,
    or None. A row applies only to its origins and channels, so a path with no
    row reads nothing in the ``fcc_revocation`` stage.
    """
    ref: str
    origin_keys: tuple
    channels: tuple
    source: str
    scope: str
    cite: str
    reader: object


_HONOUR_MAP: dict[str, HonourRow] = {}


def register_honoured_revocation(ref, origin_keys, channels, source, scope, cite, reader):
    """Record a revocation the named origins' provider already honours.

    A hit the map covers is enforced as ``recipient_opted_out``; every other
    revocation hit is ``revocation_reach``.
    """
    row = HonourRow(ref, tuple(origin_keys), tuple(channels), source, scope, cite, reader)
    _HONOUR_MAP[ref] = row
    return row


def honour_rows(origin_key, channel):
    return [row for row in _HONOUR_MAP.values()
            if origin_key in row.origin_keys and channel in row.channels]


class ContactRefused(UserError):
    """An enforced decision that is not allow. ``decision`` is the decision
    shape as a dict."""

    def __init__(self, decision):
        self.decision = dict(decision)
        super().__init__(self.decision.get('user_message') or 'Contact refused.')


# ---------------------------------------------------------------------------
# Server-side context
# ---------------------------------------------------------------------------

# The admission a wrapper opened for the carrier client below it. Never read
# from env.context, which any RPC caller can set.
_admission = contextvars.ContextVar('connect_contact_admission', default=None)
# The category a method hook named for the sends below it.
_category = contextvars.ContextVar('connect_contact_category', default=None)
# Set while an enforcement row's state is written by its own action.
_enforcement_change = contextvars.ContextVar('connect_contact_enforcement_change', default=False)
# Set while a ledger row is appended.
_ledger_append = contextvars.ContextVar('connect_contact_ledger_append', default=False)


@contextlib.contextmanager
def _bound(var, value):
    token = var.set(value)
    try:
        yield value
    finally:
        var.reset(token)


def admission():
    return _admission.get()


def open_admission(value):
    return _bound(_admission, value)


def method_category():
    return _category.get()


def category_scope(category, source):
    return _bound(_category, (category, source))


def enforcement_change():
    return _bound(_enforcement_change, True)


def enforcement_change_open():
    return _enforcement_change.get()


def ledger_append():
    return _bound(_ledger_append, True)


def ledger_append_open():
    return _ledger_append.get()


# ---------------------------------------------------------------------------
# Destinations and commitments
# ---------------------------------------------------------------------------

def _strip_prefix(value):
    value = (value or '').strip()
    low = value.lower()
    for prefix in ('whatsapp:', 'tel:', 'sms:'):
        if low.startswith(prefix):
            return value[len(prefix):].strip()
    return value


def normalize_destination(dialed, default_region='US'):
    """E.164 for a dialable number, ``sip:user@host`` for a SIP URI whose
    user part is not a number, '' otherwise."""
    if not dialed or not isinstance(dialed, str):
        return ''
    value = _strip_prefix(dialed)
    if value.lower().startswith(('sip:', 'sips:')):
        user, _, host = value.split(':', 1)[1].partition('@')
        user = user.split(';')[0]
        host = host.split(';')[0].split('?')[0].lower()
        e164 = _parse_e164(user, default_region)
        if e164:
            return e164
        return 'sip:%s@%s' % (user.lower(), host) if user and host else ''
    return _parse_e164(value, default_region)


def _parse_e164(raw, default_region):
    raw = (raw or '').strip()
    if not raw or any(c.isalpha() for c in raw):
        return ''
    if raw.startswith('00'):
        raw = '+' + raw[2:]
    region = None if raw.startswith('+') else default_region
    try:
        number = phonenumbers.parse(raw, region)
    except phonenumbers.NumberParseException:
        return ''
    if not phonenumbers.is_possible_number(number):
        return ''
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def is_e164(value):
    return bool(value) and value.startswith('+') and value[1:].isdigit()


def commitment(key, e164):
    """HMAC of a destination, so the ledger never stores the number."""
    return hmac.new(key.encode(), (e164 or '').encode(), hashlib.sha256).hexdigest()


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), default=str)


# ---------------------------------------------------------------------------
# Bounded reads
# ---------------------------------------------------------------------------

def saved_lock_timeout(cr):
    """The caller's lock_timeout, read inside a savepoint."""
    with cr.savepoint():
        cr.execute("SELECT current_setting('lock_timeout')")
        return cr.fetchone()[0]


@contextlib.contextmanager
def bounded_stage(cr, saved, timeout=LOCK_TIMEOUT):
    """Run one stage in a savepoint with a bounded lock wait.

    The bound and its restore are inside the savepoint, so a SQL fault rolls
    back to it and leaves the caller's transaction usable with its own
    lock_timeout. ``set_config(..., true)`` changes are undone by that
    rollback. With ``saved`` None the caller's setting is unknown, so the
    stage runs unbounded rather than leave the bound behind.
    """
    with cr.savepoint():
        if saved is not None:
            cr.execute("SELECT set_config('lock_timeout', %s, true)", [timeout])
        yield
        if saved is not None:
            cr.execute("SELECT set_config('lock_timeout', %s, true)", [saved])


@contextlib.contextmanager
def bounded_reads(cr, timeout=LOCK_TIMEOUT):
    """One bounded section for a caller outside the gate, such as a dial guard."""
    saved = saved_lock_timeout(cr)
    with bounded_stage(cr, saved, timeout):
        yield


def bound_cursor(cr):
    """Bound a dedicated cursor's waits for the rest of its transaction."""
    cr.execute("SELECT set_config('lock_timeout', %s, true)", [LOCK_TIMEOUT])
    cr.execute("SELECT set_config('statement_timeout', %s, true)", [STATEMENT_TIMEOUT])


def unregistered_code_raises():
    return bool(config['test_enable'])
