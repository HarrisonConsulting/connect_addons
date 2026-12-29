"""Keep the shared webhook token out of the HTTP access log.

FreeSWITCH carries the token in the address of a recording or voicemail
upload, and in ``?token=`` of a parking request. The HTTP server logs every
address, and a stack dump names the address each thread serves, so the token is
masked before the line is written.
"""
import logging
import re

MASK = '[redacted]'
_SLASH = r'(?:/|%2f)+'
_ROUTE = re.compile(r'(?i)' + _SLASH + 'freeswitch' + _SLASH)
_SEGMENT = re.compile(
    r'(?i)(' + _SLASH + 'freeswitch' + _SLASH + 'webhook' + _SLASH + '(?:recording|voicemail)' + _SLASH + ')'
    r'(?:(?!%2f)[^\s/?"<>])+')
_PARAMETER = re.compile(r'(?i)((?:[?&;]|%3f|%26|%3b)token(?:=|%3d))(?:(?!%26)[^\s&"<>])+')


def hide_token(text):
    """TEXT with the token of every FreeSWITCH address masked."""
    if not _ROUTE.search(text):
        return text
    return _PARAMETER.sub(r'\1' + MASK, _SEGMENT.sub(r'\1' + MASK, text))


class HideWebhookToken(logging.Filter):
    connect_freeswitch_token = True

    def filter(self, record):
        try:
            message = record.getMessage()
        except Exception:  # a malformed line is the handler's to report
            return True
        hidden = hide_token(message)
        if hidden != message:
            record.msg, record.args = hidden, ()
        # A formatter may use these instead of the message.
        for name in ('colored_message', 'http_request_line'):
            value = getattr(record, name, None)
            if isinstance(value, str):
                setattr(record, name, hide_token(value))
        return True


for _name in ('werkzeug', 'odoo.http.server', 'longpolling', 'odoo.tools.misc'):
    _access_logger = logging.getLogger(_name)
    if not any(getattr(item, 'connect_freeswitch_token', False) for item in _access_logger.filters):
        _access_logger.addFilter(HideWebhookToken())
