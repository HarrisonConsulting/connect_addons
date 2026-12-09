"""Move message media into connect.message.media and off carrier URLs.

Three old shapes become one: the single media_url columns of a message, an
<img> or anchor a provider wrote into the body, and a carrier URL embedded in
a chatter post. Each ends as a media row served from our own route, queued for
archiving and, where the carrier owns it, deletion. Safe to run again.

This runs after every module has loaded: which hosts count as trusted media
hosts is answered by the installed provider modules, and queueing a copy for
the carrier delete depends on that answer.
"""

import logging
import re

from odoo import SUPERUSER_ID, api
from odoo.tools.sql import column_exists

_logger = logging.getLogger(__name__)

MEDIA_TAG_RE = re.compile(
    r'<img\b[^>]*?\bsrc\s*=\s*["\'](?P<img>https?://[^"\']+)["\'][^>]*>'
    r'|<a\b[^>]*?\bhref\s*=\s*["\'](?P<a>https?://[^"\']+)["\'][^>]*>.*?</a>',
    re.IGNORECASE | re.DOTALL)


def _import_single_media_columns(cr):
    """One media row per message that holds the old single-media columns."""
    if not column_exists(cr, 'connect_message', 'media_url'):
        return
    cr.execute("""
        INSERT INTO connect_message_media
            (message_id, sequence, media_url, content_type,
             create_uid, create_date, write_uid, write_date)
        SELECT m.id, 0, m.media_url, m.media_content_type,
               %(uid)s, now() AT TIME ZONE 'UTC', %(uid)s, now() AT TIME ZONE 'UTC'
          FROM connect_message m
         WHERE COALESCE(m.media_url, '') <> ''
           AND NOT EXISTS (SELECT 1 FROM connect_message_media x
                            WHERE x.message_id = m.id AND x.media_url = m.media_url)
    """, {'uid': SUPERUSER_ID})
    cr.execute('ALTER TABLE connect_message DROP COLUMN media_url')
    cr.execute('ALTER TABLE connect_message DROP COLUMN IF EXISTS media_content_type')


def _lift_body_media(env):
    """Turn <img> and anchor tags in a body into media rows and remove the tags."""
    env.cr.execute("""
        SELECT id FROM connect_message
         WHERE body ~* '<img[^>]+src|<a[^>]+href'
    """)
    Media = env['connect.message.media']
    settings = env['connect.settings'].sudo()
    for (message_id,) in env.cr.fetchall():
        message = env['connect.message'].browse(message_id)
        known = set(message.media_ids.mapped('media_url'))
        urls = []

        def strip(match):
            url = match.group('img') or match.group('a')
            if settings._is_trusted_media_url(url):
                urls.append(url)
                return ''
            return match.group(0)

        body = MEDIA_TAG_RE.sub(strip, message.body or '').strip()
        if not urls:
            continue
        sequence = len(message.media_ids)
        new = []
        for url in dict.fromkeys(urls):
            if url in known:
                continue
            new.append({'message_id': message.id, 'sequence': sequence, 'media_url': url})
            sequence += 1
        if new:
            Media.create(new)
        values = {
            'body': body,
            'num_media': max(message.num_media, len(message.media_ids)),
        }
        # A WhatsApp row keeps its type: the 24-hour window lookup reads it.
        if message.message_type in (False, '', 'sms'):
            values['message_type'] = 'mms'
        message.write(values)


CHATTER_BATCH = 500


def _rewrite_chatter(env):
    """Replace a carrier URL in a chatter post with our own media route.

    One pass over mail_message per batch of media URLs.
    """
    cr = env.cr
    cr.execute("""
        SELECT id, media_url FROM connect_message_media
         WHERE COALESCE(media_url, '') <> ''
         ORDER BY id
    """)
    routes = {url: '/connect/message/media/%d' % media_id for media_id, url in cr.fetchall()}
    urls = sorted(routes, key=len, reverse=True)
    for start in range(0, len(urls), CHATTER_BATCH):
        batch = urls[start:start + CHATTER_BATCH]
        cr.execute("""
            SELECT id, body FROM mail_message
             WHERE EXISTS (SELECT 1 FROM unnest(%(urls)s) AS u
                            WHERE position(u in mail_message.body) > 0)
        """, {'urls': batch})
        for message_id, body in cr.fetchall():
            for url in batch:
                body = body.replace(url, routes[url])
            cr.execute('UPDATE mail_message SET body = %s WHERE id = %s', [body, message_id])


def _default_delete_setting(env):
    """A neutralized copy never deletes at a production carrier."""
    icp = env['ir.config_parameter'].sudo()
    enabled = not icp.get_param('database.is_neutralized')
    env['connect.settings'].sudo().search([]).with_context(skip_icp_sync=True).write({
        'delete_provider_media': enabled,
    })
    icp.set_param('connect.delete_provider_media', 'True' if enabled else 'False')


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    _import_single_media_columns(cr)
    _lift_body_media(env)
    _rewrite_chatter(env)
    env['connect.message.media'].search([])._queue_provider_delete()
    _default_delete_setting(env)
    _logger.info('Message media moved to connect.message.media')
