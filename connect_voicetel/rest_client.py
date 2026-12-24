# -*- coding: utf-8 -*-
"""VoiceTel numbers and messaging REST client.

One request per call. The bearer key travels only in the Authorization
header: it is never logged, never placed in a URL, and never chained into
an exception. No ORM here.
"""
import logging

import requests

from .tools import API_HOST_ZONE, in_zone, normalize_host

logger = logging.getLogger(__name__)

TIMEOUT = (5, 20)
# The carrier states that nothing changed for these answers.
NOTHING_CHANGED_STATUSES = (400, 401, 402, 403)


class VoiceTelRestError(Exception):
    """A refused or failed REST request.

    ``nothing_changed`` is True only when VoiceTel states that the request
    had no effect, so the same step may be retried under a new key.
    """

    def __init__(self, code, http_status, message, nothing_changed=False):
        super().__init__(message)
        self.code = str(code)
        self.http_status = http_status
        self.message = message
        self.nothing_changed = bool(nothing_changed)

    @property
    def outcome_unknown(self):
        """True when the request may have taken effect: no answer, a redirect or a 5xx."""
        if self.nothing_changed:
            return False
        return self.code == 'network' or 300 <= self.http_status < 400 or self.http_status >= 500

    def __str__(self):
        return self.message


def _error_parts(body, http_status):
    """Code and message from either error envelope VoiceTel uses."""
    if isinstance(body, dict):
        error = body.get('error')
        if isinstance(error, dict):
            return (error.get('code') or http_status,
                    error.get('message') or 'VoiceTel refused the request.')
    if isinstance(body, list) and body and isinstance(body[0], dict):
        first = body[0]
        return (first.get('code') or http_status,
                first.get('description') or first.get('message')
                or 'VoiceTel refused the request.')
    return http_status, 'VoiceTel answered with HTTP {}.'.format(http_status)


class RestClient:
    """Bearer-key client for https://<host>/v2.2 and https://<host>/v2/csp."""

    def __init__(self, host, key, allow_custom_host=False):
        self.host = normalize_host(host)
        if not self.host or not (allow_custom_host or in_zone(self.host, API_HOST_ZONE)):
            raise VoiceTelRestError(
                'host', 0, 'The VoiceTel REST host must be under {}.'.format(API_HOST_ZONE),
                nothing_changed=True)
        if not key:
            raise VoiceTelRestError(
                'no_key', 0, 'Save the VoiceTel numbers and messaging key first.',
                nothing_changed=True)
        self._key = key

    def _session(self):
        session = requests.Session()
        session.trust_env = False
        return session

    def request(self, method, path, params=None, body=None, headers=None,
                safe_502=False):
        """Send one request; return (http_status, data).

        ``data`` is the ``data`` member of a ``{status, data}`` answer, the
        bare body of a CSP answer, or None when there is no body.
        ``safe_502`` marks an endpoint whose 502 states that nothing was
        written (orders).
        """
        send_headers = {
            'Accept': 'application/json',
            'Authorization': 'Bearer {}'.format(self._key),
        }
        send_headers.update(headers or {})
        url = 'https://{}{}'.format(self.host, path)
        answered = False
        try:
            response = self._session().request(
                method, url, params=params, json=body, headers=send_headers,
                timeout=TIMEOUT, allow_redirects=False)
            answered = True
        except requests.RequestException:
            logger.warning('VoiceTel REST %s %s: no answer', method, path)
        if not answered:
            # Raised outside the except block so the error carries no context
            # that reaches the request and its Authorization header.
            raise VoiceTelRestError(
                'network', 0, 'VoiceTel did not answer, so the outcome is not known.')
        status = response.status_code
        parsed = self._json(response)
        if 200 <= status < 300 and not (
                isinstance(parsed, dict) and parsed.get('status') == 'error'):
            if isinstance(parsed, dict) and parsed.get('status') == 'success':
                return status, parsed.get('data')
            return status, parsed
        if 300 <= status < 400:
            raise VoiceTelRestError(
                'redirect', status, 'VoiceTel answered with a redirect, which is not followed.')
        code, message = _error_parts(parsed, status)
        nothing_changed = status in NOTHING_CHANGED_STATUSES or (
            safe_502 and status == 502)
        logger.info('VoiceTel REST %s %s: HTTP %s', method, path, status)
        raise VoiceTelRestError(code, status, message, nothing_changed)

    @staticmethod
    def _json(response):
        if not getattr(response, 'content', None) and not getattr(response, 'text', ''):
            return None
        try:
            return response.json()
        except ValueError:
            return None
