"""Application parameter metadata and rejection of unresolved credential values."""
import hashlib
import json


def parameter_key(binding, name):
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True,
        separators=(',', ':')).encode()).hexdigest()
    return 'connect.textable.%s.%s' % (digest, name)


def credential(value):
    # Never send a custody URI (including transparent encrypted/base64 forms).
    if (not isinstance(value, str) or not value or len(value) > 4096
            or ':' in value or any(ord(c) < 33 or ord(c) == 127 for c in value)):
        raise ValueError('Credential unavailable')
    return value
