import logging
from urllib.parse import unquote, urljoin, urlparse

import requests

from odoo import _
from odoo.exceptions import UserError

logger = logging.getLogger(__name__)

MEDIA_MAX_BYTES = 25 * 1024 * 1024
RECORDING_MAX_BYTES = 512 * 1024 * 1024
MAX_REDIRECTS = 3
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
# Types the browser may render inline. Anything else is sent as a download.
INLINE_IMAGE_TYPES = frozenset({
    'image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/bmp',
})
INLINE_MEDIA_PREFIXES = ('audio/', 'video/')
# Types kept as the carrier announced them. Anything else is stored as an
# opaque download so a sender-chosen type never reaches a browser.
DOWNLOAD_TYPES = frozenset({'application/pdf'})
OPAQUE_TYPE = 'application/octet-stream'


class TransientMediaError(ValueError):
    """A media host that may answer on a later attempt."""


def has_dot_segment(path):
    """True when a URL path holds a '.' or '..' segment, literal or percent-encoded.

    The HTTP client resolves dot segments before it sends the request, so a
    prefix check on the raw path can pass a URL that is fetched from another
    directory.
    """
    for segment in (path or '').split('/'):
        decoded = unquote(unquote(segment))
        if decoded in ('.', '..') or segment.lower().startswith('%2e%2e'):
            return True
    return False


def path_is_under(path, prefix):
    """True when path sits under the directory prefix, with no dot segments."""
    return path.startswith(prefix) and not has_dot_segment(path)


def normalize_content_type(content_type):
    """The bare lower-case media type, without parameters."""
    return (content_type or '').split(';')[0].strip().lower()


def is_inline_type(content_type):
    """True when the browser may render this type inline."""
    if content_type in INLINE_IMAGE_TYPES:
        return True
    return content_type.startswith(INLINE_MEDIA_PREFIXES) and content_type.count('/') == 1


def safe_content_type(content_type):
    """The announced type when it is on the safe list, else an opaque download type."""
    content_type = normalize_content_type(content_type)
    if is_inline_type(content_type) or content_type in DOWNLOAD_TYPES:
        return content_type
    return OPAQUE_TYPE


def audio_content_type(content_type):
    """The announced type when it is audio, else audio/wav.

    Recordings and voicemail are always audio. A carrier that omits the type
    or answers octet-stream would otherwise hand Safari and iOS an audio
    element with a type it refuses to play.
    """
    content_type = normalize_content_type(content_type)
    if content_type.startswith('audio/') and content_type.count('/') == 1:
        return content_type
    return 'audio/wav'


def sniffed_audio_type(data):
    """audio/wav for a RIFF container, audio/mpeg for an ID3 tag or an MPEG audio frame, else None.

    An MPEG frame starts with eleven set sync bits, a version other than the
    reserved one and a layer other than the reserved one. ADTS AAC shares the
    sync bits and has layer 0, so it is not named mpeg.
    """
    if data[:4] == b'RIFF':
        return 'audio/wav'
    if data[:3] == b'ID3':
        return 'audio/mpeg'
    if len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0:
        if (data[1] >> 1) & 3 != 0 and (data[1] >> 3) & 3 != 1:
            return 'audio/mpeg'
    return None


class MediaGoneError(ValueError):
    """The carrier answered that it holds no media at this address."""


def fetch_trusted_media(settings, url, max_bytes=MEDIA_MAX_BYTES):
    """Download carrier media. Returns (bytes, announced content type).

    Every hop, the first included, must be https on a host a provider admits.
    Credentials go only to the host of the first request. Errors name a host
    and a status, never a URL, because a media URL can carry a signature.
    """
    first_host = None
    auth = None
    for _hop in range(MAX_REDIRECTS + 1):
        parsed = urlparse(url or '')
        host = (parsed.hostname or '').lower()
        if parsed.scheme != 'https' or has_dot_segment(parsed.path) or not settings._is_trusted_media_url(url):
            raise UserError(_('Media host is not a trusted provider host.'))
        if first_host is None:
            first_host = host
            auth = settings._get_media_auth(url)
        hop_auth = auth if host == first_host else None
        try:
            with requests.get(
                    url, auth=hop_auth, stream=True, timeout=30, allow_redirects=False,
                    headers={'Accept-Encoding': 'identity'}) as response:
                if response.status_code in REDIRECT_STATUSES:
                    location = response.headers.get('Location')
                    if not location:
                        raise ValueError('Carrier host {} redirected without a location'.format(host))
                    url = urljoin(url, location)
                    continue
                if response.status_code >= 400:
                    failure = (TransientMediaError if response.status_code >= 500
                               else MediaGoneError if response.status_code in (404, 410) else ValueError)
                    raise failure('Carrier host {} answered HTTP {}'.format(
                        host, response.status_code))
                return _read_body(response, host, max_bytes)
        except requests.RequestException as error:
            raise TransientMediaError('Carrier host {} could not be read: {}'.format(
                host, type(error).__name__)) from None
    raise ValueError('Carrier host {} redirected too many times'.format(first_host))


def _read_body(response, host, max_bytes):
    announced = response.headers.get('Content-Length')
    chunks = []
    size = 0
    for chunk in response.iter_content(chunk_size=8192):
        size += len(chunk)
        if size > max_bytes:
            raise ValueError('The carrier media is larger than {} bytes'.format(max_bytes))
        chunks.append(chunk)
    if announced and announced.isdigit() and int(announced) != size:
        raise ValueError('Carrier host {} sent {} bytes of {} announced'.format(
            host, size, announced))
    content = b''.join(chunks)
    if not content:
        raise ValueError('The carrier returned empty media')
    return content, normalize_content_type(response.headers.get('Content-Type'))
