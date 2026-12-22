"""Native APIdaze REST. No generic URL or mutation escape hatch."""
from collections import namedtuple
import json
import re
import time
from uuid import UUID
import requests

HOST = 'https://cpaas-api.voipinnovations.com'
MAX_BYTES = 65536
AUDIO_MAX_BYTES = 8 * 1024 * 1024
# The most the carrier allows for a dial timeout. The line's ring limit sets the value.
MAX_RING_SECONDS = 600

# Connect and read timeouts, and the most a whole request may take, in seconds.
Budget = namedtuple('Budget', 'connect read wall')
DEFAULT_BUDGET = Budget(3, 10, 15)
# A script fetch waits on this GET in a worker it shares with every other webhook.
SCRIPT_GET_BUDGET = Budget(1, 2, 3)


class ProviderError(Exception):
    """A request that did not give an answer. CODE says why, and STATUS is the HTTP status when there was one."""

    def __init__(self, code='unknown', status=None):
        self.code = code
        self.status = status
        super().__init__('APIdaze request outcome: ' + code)


def call_uuid(value):
    if not isinstance(value, str) or len(value) != 36:
        raise ProviderError('invalid_call')
    try:
        if str(UUID(value)) != value.lower():
            raise ValueError()
    except ValueError:
        raise ProviderError('invalid_call') from None
    return value.lower()


def number(value):
    if not isinstance(value, str) or not re.fullmatch(r'\+[1-9][0-9]{7,14}', value):
        raise ProviderError('invalid_number')
    return value


def wire(value):
    """A validated E.164 number as APIdaze accepts it: digits without the plus.

    The provider answers a plus-prefixed number with UNALLOCATED NUMBER.
    """
    return number(value)[1:]


class Client:
    def __init__(self, api_key, secret, budget=DEFAULT_BUDGET):
        if not isinstance(api_key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', api_key):
            raise ProviderError('configuration')
        if not isinstance(secret, str) or not secret or len(secret) > 1024:
            raise ProviderError('configuration')
        self._key, self._secret, self._budget = api_key, secret, budget

    def _request(self, method, path, body=None):
        # Session has no retries, environment proxies, netrc, cookies or redirects.
        try:
            with requests.Session() as session:
                session.trust_env = False
                started = time.monotonic()
                with session.request(
                    method, HOST + '/' + self._key + '/' + path,
                    params={'api_secret': self._secret}, json=body,
                    headers={'Accept': 'application/json'},
                    timeout=(self._budget.connect, self._budget.read),
                    allow_redirects=False, stream=True,
                ) as response:
                    status = response.status_code
                    if status in (401, 403):
                        raise ProviderError('unauthorized', status)
                    if status == 404 and method != 'POST':
                        raise ProviderError('absent', status)
                    if not 200 <= status < 300:
                        raise ProviderError('http_error', status)
                    # What these two answer decides nothing: a read afterwards does.
                    if method in ('DELETE', 'PUT'):
                        return None
                    chunks, size = [], 0
                    # Check the wall budget after every decoded byte: a peer
                    # dripping fewer than 4096 bytes must not evade the budget.
                    for chunk in response.iter_content(1):
                        size += len(chunk)
                        if size > MAX_BYTES or time.monotonic() - started > self._budget.wall:
                            raise ProviderError('unknown')
                        chunks.append(chunk)
                    return json.loads(b''.join(chunks))
        except ProviderError:
            raise
        except (requests.ConnectionError, requests.Timeout):
            # Do not chain requests exceptions: they contain the credential URL.
            raise ProviderError('unreachable') from None
        except Exception:
            raise ProviderError('unknown') from None

    def _audio(self, method, path):
        """The bytes of one recording. A redirect is an error and is not followed.

        The address is the same shape as every other request. Nothing here returns it.
        """
        try:
            with requests.Session() as session:
                session.trust_env = False
                started = time.monotonic()
                with session.request(
                    method, HOST + '/' + self._key + '/' + path,
                    params={'api_secret': self._secret},
                    headers={'Accept': 'audio/wav'},
                    timeout=(self._budget.connect, self._budget.read),
                    allow_redirects=False, stream=True,
                ) as response:
                    if response.status_code == 404:
                        raise ProviderError('absent')
                    if not 200 <= response.status_code < 300:
                        raise ProviderError('unknown')
                    chunks, size = [], 0
                    for chunk in response.iter_content(4096):
                        if time.monotonic() - started > self._budget.wall:
                            raise ProviderError('unknown')
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > AUDIO_MAX_BYTES:
                            raise ProviderError('unknown')
                        chunks.append(chunk)
                    return b''.join(chunks)
        except ProviderError:
            raise
        except Exception:
            raise ProviderError('unknown') from None

    def originate(self, endpoint, caller, nonce, region, dial_timeout=30, transfer_on_ring=False):
        return self._request('POST', 'calls', {
            'type': 'sipaccount', 'call_to': endpoint, 'call_from': wire(caller),
            'webhook_destination': nonce, 'webhook_caller_id': endpoint,
            'region': region, 'dial_timeout': max(1, min(MAX_RING_SECONDS, int(dial_timeout))), 'transfer_on_ring': transfer_on_ring is True,
        })

    def call(self, sid):
        return self._request('GET', 'calls/' + call_uuid(sid))

    def children(self, sid):
        return self._request('GET', 'calls/children/' + call_uuid(sid))

    # Reads of the account.
    def validates(self):
        return self._request('GET', 'validates')

    def numbers(self):
        return self._request('GET', 'numbers')

    def external_scripts(self):
        return self._request('GET', 'externalscripts')

    def update_external_script(self, script_id, url, sms_url):
        """Point this application's one script at URL.

        sms_url is required because the PUT sets both: leaving it out could cut off texts.
        """
        if isinstance(script_id, bool) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', str(script_id)):
            raise ProviderError('unexpected_shape')
        if not isinstance(url, str) or not url.startswith('https://'):
            raise ProviderError('configuration')
        return self._request('PUT', 'externalscripts/%s' % script_id, {'url': url, 'sms_url': sms_url})

    # Recording.
    # There is no carrier delete here on purpose. An APIdaze recording is a
    # connect.apidaze.recording row whose audio is read from the carrier on
    # each play (recording_audio); no copy of ours exists yet, so deleting at
    # the carrier would destroy the only one. The carrier delete after
    # archiving (connect.recording) waits until these recordings are archived.
    # DELETE calls/<uuid>/recording below stops a live recording; it deletes nothing.
    def start_recording(self, sid):
        return self._request('POST', 'calls/%s/recording' % call_uuid(sid), {})

    def stop_recording(self, sid):
        self._request('DELETE', 'calls/%s/recording' % call_uuid(sid))

    def recordings(self, sid):
        return self._request('GET', 'calls/%s/recordings' % call_uuid(sid))

    def recording_audio(self, sid, ref):
        """The bytes of one recording on SID. REF is the carrier's name for it, never an address."""
        if not isinstance(ref, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', ref):
            raise ProviderError('unexpected_shape')
        return self._audio('GET', 'calls/%s/recordings/%s' % (call_uuid(sid), ref))

    def hangup(self, sid):
        try:
            self._request('DELETE', 'calls/' + call_uuid(sid))
        except ProviderError as exc:
            if exc.code != 'absent':
                raise


def fetch_route(url, budget=DEFAULT_BUDGET):
    """GET one public address and return (status, content type, body text), or raise ProviderError('unreachable').

    No redirect, proxy, cookie or retry. A body over MAX_BYTES, or one still arriving when the wall budget
    is spent, is no answer.
    """
    try:
        with requests.Session() as session:
            session.trust_env = False
            started = time.monotonic()
            with session.get(url, timeout=(budget.connect, budget.read), allow_redirects=False,
                             stream=True) as response:
                chunks, size = [], 0
                for chunk in response.iter_content(1):
                    size += len(chunk)
                    if size > MAX_BYTES or time.monotonic() - started > budget.wall:
                        raise ProviderError('unreachable')
                    chunks.append(chunk)
                return (response.status_code, response.headers.get('Content-Type', ''),
                        b''.join(chunks).decode('utf-8', 'replace'))
    except Exception:
        # Do not chain: a requests or urllib3 exception contains the address.
        raise ProviderError('unreachable') from None
