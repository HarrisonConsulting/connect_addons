"""One renderer for every player, image link and empty state Connect shows.

Every source is escaped before it lands in an Html field that is not
sanitised, because a source can be a webhook-supplied URL.
"""

from markupsafe import Markup, escape

MEDIA_CLASS = 'o_connect_media'


def audio_player(src, mime=None):
    """An audio player for ``src`` that loads only its metadata."""
    type_attr = Markup(' type="{}"').format(mime) if mime else Markup('')
    return Markup(
        '<audio class="{} o_connect_media_audio" controls="controls" '
        'preload="metadata"><source src="{}"{}/></audio>'
    ).format(MEDIA_CLASS, src, type_attr)


def image_link(src):
    """An image that opens full size in a new tab."""
    return Markup(
        '<a href="{src}" target="_blank" rel="noopener">'
        '<img class="{cls} o_connect_media_image" src="{src}" alt="Image"/></a>'
    ).format(src=src, cls=MEDIA_CLASS)


def video_player(src, mime=None):
    """A video player for ``src`` that loads only its metadata."""
    type_attr = Markup(' type="{}"').format(mime) if mime else Markup('')
    return Markup(
        '<a href="{src}" target="_blank" rel="noopener">'
        '<video class="{cls} o_connect_media_video" controls="controls" '
        'preload="metadata"><source src="{src}"{type}/></video></a>'
    ).format(src=src, cls=MEDIA_CLASS, type=type_attr)


def download_link(src, label):
    """A link that downloads media the browser may not render inline."""
    return Markup(
        '<a href="{}" target="_blank" rel="noopener">{}</a>'
    ).format(src, label)


def placeholder(text, tone='muted'):
    """A one-line note that stands in for media that cannot be shown.

    ``tone`` is ``muted`` or ``danger``.
    """
    css = 'text-danger' if tone == 'danger' else 'text-muted'
    return Markup('<span class="{}">{}</span>').format(css, escape(text))
