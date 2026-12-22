# -*- coding: utf-8 -*-
"""Hostname rules shared by the settings constraints and the migration.

No ORM here: the 19.0.4.0.0 pre-migration imports this before the
module's models are loaded.
"""
from urllib.parse import urlsplit
from uuid import UUID

DEFAULT_VOICETEL_API_HOST = 'voiceml.voicetel.com'
DEFAULT_VOICETEL_SIP_SUFFIX = 'vml.voice.tel'
# The API key is sent to the API host and the SIP registrar only
# authenticates under the suffix, so both are held to VoiceTel's own zones
# unless connect.voicetel_allow_custom_host is set.
API_HOST_ZONE = 'voicetel.com'
SIP_SUFFIX_ZONE = 'voice.tel'


def canonical_call_sid(value):
    """VoiceML's raw UUID and REST CA identifier name the same call.

    Only a canonical hyphenated UUID is transformed. Existing CA identifiers,
    missing values and other provider identifiers retain their exact value.
    """
    if not isinstance(value, str) or len(value) != 36:
        return value
    try:
        parsed = UUID(value)
        if str(parsed) == value.lower():
            return 'CA' + parsed.hex
    except ValueError:
        pass
    return value


def signed_url(url):
    """The URL as VoiceML signed it: always https.

    Only the scheme is rewritten, so an ``http:`` inside the query string
    (a callback URL passed as a parameter) is left alone.
    """
    return urlsplit(url)._replace(scheme='https').geturl()


def canonical_call_params(params):
    """Copy authenticated callback parameters, preserving the signed form."""
    return {key: canonical_call_sid(value) if key in ('CallSid', 'ParentCallSid') else value
            for key, value in params.items()}


def normalize_host(value):
    """Bare lowercase hostname of ``value``: no scheme, userinfo, port or path.

    Returns '' when nothing usable is left or when the value carries
    userinfo (credentials in a host setting are refused, not stripped).
    """
    value = (value or '').strip()
    if not value:
        return ''
    if '//' not in value:
        value = '//' + value
    try:
        parts = urlsplit(value)
        if parts.username or parts.password:
            return ''
        host = (parts.hostname or '').strip('.').lower()
    except ValueError:
        return ''
    return host


def in_zone(host, zone):
    """True when ``host`` is ``zone`` or a name under it."""
    host = (host or '').lower()
    return bool(host) and (host == zone or host.endswith('.' + zone))
