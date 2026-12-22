# -*- coding: utf-8 -*-
"""Logging utilities — sanitization shared across dispatcher / reservation /
task / agent / channel / health / migration loggers.

Caller phone numbers, customer names, audio URLs and carrier auth tokens
MUST NOT appear in logs. CallSids ARE loggable (carrier-side opaque IDs).

The sanitizer masks via SHA-1 short hash so cross-line correlation still
works without revealing the underlying value. Imported wherever a payload-
bearing dict is logged at INFO/WARNING/ERROR/DEBUG.
"""

import hashlib


# Process-scoped cache of the 8-char DB UUID short. A worker restart
# re-reads from ir_config_parameter on first access.
_DB_UUID_SHORT = None


def _get_db_uuid_short(env):
    """Return the 8-char DB UUID short, lazily cached at module level.

    Used to namespace carrier conference room names (``task-{8hex}-{id}``)
    so a prod->staging restore on a SHARED carrier account cannot collide
    on conference rooms after task ids overlap.

    Falls back to 'unknown' if database.uuid is not set (fresh DB before
    base init has populated it).

    Lives here (not in a model file) for import-stability.
    """
    global _DB_UUID_SHORT
    if _DB_UUID_SHORT is None:
        uuid = env['ir.config_parameter'].sudo().get_param(
            'database.uuid', '') or ''
        _DB_UUID_SHORT = uuid.replace('-', '')[:8] if uuid else 'unknown'
    return _DB_UUID_SHORT


_REDACT_KEYS = (
    'auth_token', 'authtoken', 'password', 'secret',
    'caller_number', 'caller_from_uri', 'callback_number',
    'customer_name', 'partner_name',
)


def sanitize_payload(payload):
    """Return a copy of `payload` with sensitive keys masked.

    Used at every controller-boundary log line carrying request data.
    Idempotent on already-redacted strings; nested dicts recurse.
    """
    if not isinstance(payload, dict):
        return payload
    out = {}
    for k, v in payload.items():
        if isinstance(v, dict):
            out[k] = sanitize_payload(v)
            continue
        lk = k.lower()
        if any(rk in lk for rk in _REDACT_KEYS):
            if v is None or v == '':
                out[k] = v
            else:
                digest = hashlib.sha1(
                    str(v).encode('utf-8', 'replace')).hexdigest()[:8]
                out[k] = f'<redacted:{digest}>'
        elif lk in ('audio_url',) or 'token' in lk:
            out[k] = '<redacted>'
        else:
            out[k] = v
    return out
