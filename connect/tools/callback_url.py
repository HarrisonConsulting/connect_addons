"""The public address a phone service calls back on."""
from urllib.parse import urlsplit

# The system parameter holding one provider's own address, by its `connect.tool` adapter key.
CALLBACK_URL = 'connect.callback_url.%s'


def callback_origin(text):
    """TEXT as an https address with nothing after the host and port, or '' when it is anything else."""
    try:
        parts = urlsplit((text or '').strip())
        port = parts.port
    except ValueError:
        return ''
    host = parts.hostname or ''
    if (parts.scheme != 'https' or '.' not in host or parts.username is not None or parts.password is not None
            or parts.path not in ('', '/') or parts.query or parts.fragment):
        return ''
    return 'https://%s%s' % (host, ':%d' % port if port else '')
