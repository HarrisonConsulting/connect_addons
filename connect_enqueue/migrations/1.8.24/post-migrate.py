# -*- coding: utf-8 -*-

import logging
from urllib.parse import urlsplit

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def _column_exists(cr, table, column):
    cr.execute("""
        SELECT 1
          FROM information_schema.columns
         WHERE table_name = %s
           AND column_name = %s
    """, (table, column))
    return bool(cr.fetchone())


def migrate(cr, version):
    if not version:
        return

    has_overflow_message = _column_exists(cr, 'connect_queue', 'overflow_message')
    has_wait_music_url = _column_exists(cr, 'connect_queue', 'wait_music_url')
    if not has_overflow_message and not has_wait_music_url:
        _logger.info('[migration:1.8.24] event=legacy_queue_audio_columns_missing')
        return

    env = api.Environment(cr, SUPERUSER_ID, {})
    Audio = env['connect.audio'].sudo().with_context(mail_create_nosubscribe=True)
    Queue = env['connect.queue'].sudo().with_context(active_test=False)

    cr.execute(f"""
        SELECT id, name,
               {'overflow_message' if has_overflow_message else 'NULL'} AS overflow_message,
               {'wait_music_url' if has_wait_music_url else 'NULL'} AS wait_music_url,
               overflow_audio_id, wait_music_audio_id
          FROM connect_queue
    """)
    for queue_id, queue_name, overflow_message, wait_music_url, overflow_audio_id, wait_music_audio_id in cr.fetchall():
        queue = Queue.browse(queue_id).exists()
        if not queue:
            continue
        vals = {}
        if overflow_message and not overflow_audio_id:
            audio = Audio.create({
                'name': f'{queue_name or "Queue"} Overflow Message',
                'source': 'twilio_tts',
                'static_text': overflow_message,
                'state': 'reviewed',
            })
            vals['overflow_audio_id'] = audio.id
            _logger.info(
                '[migration:1.8.24] event=overflow_audio_migrated queue_id=%s audio_id=%s',
                queue_id, audio.id)
        if wait_music_url and not wait_music_audio_id:
            if urlsplit(wait_music_url).scheme != 'https':
                _logger.warning(
                    '[migration:1.8.24] event=wait_music_audio_skipped_non_https queue_id=%s url=%s',
                    queue_id, wait_music_url)
            else:
                audio = Audio.create({
                    'name': f'{queue_name or "Queue"} Wait Music',
                    'source': 'external_url',
                    'static_url': wait_music_url,
                    'state': 'reviewed',
                })
                vals['wait_music_audio_id'] = audio.id
                _logger.info(
                    '[migration:1.8.24] event=wait_music_audio_migrated queue_id=%s audio_id=%s',
                    queue_id, audio.id)
        if vals:
            queue.write(vals)

    _logger.info('[migration:1.8.24] event=queue_audio_cutover_complete')
