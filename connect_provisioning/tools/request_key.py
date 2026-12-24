"""The request key and the payload fingerprint.

The key identifies one carrier call: the same database, company, carrier,
action, resolved payload and attempt always give the same key, and a retry
that the carrier states changed nothing moves to the next attempt. The
fingerprint drops the attempt, so one order or registration cannot be open
twice.
"""
import hashlib
import json


def canonical(value):
    """The one JSON text a payload has, whatever its key order."""
    return json.dumps(value, sort_keys=True, separators=(',', ':'), default=str)


def _digest(parts):
    return hashlib.sha256(canonical(parts).encode()).hexdigest()


def request_key(database_uuid, company_id, carrier, action, payload, attempt):
    return _digest([database_uuid, company_id, carrier, action, payload, attempt])


def payload_fingerprint(database_uuid, company_id, carrier, action, payload):
    return _digest([database_uuid, company_id, carrier, action, payload])
