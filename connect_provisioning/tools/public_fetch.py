"""A guarded GET of one public page.

https only, a 10 second timeout, a 2 MB cap, and redirects only within the
host that was asked for. A host that resolves to a private, loopback or
link-local address is refused, and the connection goes to the address that
was checked, so the name cannot resolve somewhere else between the check and
the request. The caller gets a Fetched, never an exception, so a rule turns
a failure into a message.
"""
import http.client
import ipaddress
import socket
import ssl
from collections import namedtuple
from urllib.parse import urljoin, urlsplit

TIMEOUT = 10
MAX_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
HTTPS_PORT = 443

Fetched = namedtuple('Fetched', ['status', 'text', 'url', 'error'])


def _failed(url, error):
    return Fetched(0, '', url, error)


def _public_address(host, port):
    """The first address of a host when every address it resolves to is public, else None."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError:
        return None
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if (address.is_private or address.is_loopback or address.is_link_local
                or address.is_reserved or address.is_multicast):
            return None
    return infos[0][4][0] if infos else None


class _PinnedConnection(http.client.HTTPSConnection):
    """An https connection that opens its socket to a given address and verifies the certificate for the host name."""

    def __init__(self, host, port, address):
        super().__init__(host, port, timeout=TIMEOUT, context=ssl.create_default_context())
        self._address = address

    def connect(self):
        sock = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def fetch(url):
    """GET url; return Fetched(status, text, final url, error)."""
    parts = urlsplit(url or '')
    if parts.scheme != 'https' or not parts.hostname:
        return _failed(url, 'The address must start with https://.')
    host = parts.hostname.lower()
    current = url
    try:
        for _hop in range(MAX_REDIRECTS + 1):
            hop = urlsplit(current)
            port = hop.port or HTTPS_PORT
            address = _public_address(host, port)
            if not address:
                return _failed(current, 'The host is not a public address.')
            connection = _PinnedConnection(host, port, address)
            try:
                target = (hop.path or '/') + ('?' + hop.query if hop.query else '')
                connection.request('GET', target, headers={
                    'Host': hop.netloc.rsplit('@', 1)[-1], 'Accept': 'text/html,application/xhtml+xml',
                    'Connection': 'close'})
                response = connection.getresponse()
                if response.status in (301, 302, 303, 307, 308):
                    redirect = urljoin(current, response.getheader('Location') or '')
                    redirect_parts = urlsplit(redirect)
                    if redirect_parts.scheme != 'https' or (redirect_parts.hostname or '').lower() != host:
                        return _failed(current, 'The page redirects to another host.')
                    current = redirect
                    continue
                body = response.read(MAX_BYTES + 1)
                if len(body) > MAX_BYTES:
                    return _failed(current, 'The page is larger than 2 MB.')
                encoding = response.headers.get_content_charset() or 'utf-8'
                return Fetched(response.status, body.decode(encoding, 'replace'), current, '')
            finally:
                connection.close()
        return _failed(current, 'The page redirects too many times.')
    except (OSError, http.client.HTTPException, LookupError) as error:
        return _failed(current, 'The page could not be fetched: %s.' % error.__class__.__name__)
