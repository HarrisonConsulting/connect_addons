# -*- coding: utf-8 -*-
"""Pre-migrate for 19.0.1.4.0.

Schema reconciliation runs after pre-migrate, so this is where we:

  1. Rename the DB columns that 19.0.1.4.0 renamed in the Python model:
     after_choice_message -> closing_message
     after_choice_audio_id -> closing_audio_id

     Without these renames, Odoo's schema sync would DROP the old columns
     (absent from the model) and ADD the new ones (empty), losing every
     operator-configured closing message and audio m2o.

  2. Backfill any remaining legacy text into connect.audio rows BEFORE
     dropping the text columns. For the normal upgrade path (via
     19.0.1.2.0), every callout's audio m2o is already populated — this
     step is a no-op. For the leapfrog path (<=19.0.1.1.0 straight to
     19.0.1.4.0+), 19.0.1.2.0's post-migrate lost its method dependency
     (retired here); without this backfill, operator-customized prompt
     and closing text would be silently dropped when the columns go.

  3. Drop invalid_input_message + invalid_input_audio_id, retired in this
     release as unreachable dead code (no call path ever invoked
     get_invalid_input_message — on_callout_action plays closing_message
     on every exit).

  4. Drop connect_callout.prompt_message + closing_message Text columns.
     The audio m2os are the source of truth from here on.
"""

import logging

from odoo import api, SUPERUSER_ID

logger = logging.getLogger(__name__)


def _column_exists(cr, table, column):
    cr.execute("""
        SELECT 1 FROM information_schema.columns
         WHERE table_name = %s AND column_name = %s
    """, (table, column))
    return bool(cr.fetchone())


def _backfill_text_to_audio(cr, env, text_col, audio_col):
    """Materialise any connect_callout.{text_col} that has no paired audio
    into a connect.audio row (source=twilio_tts, is_dynamic=True against
    connect.callout so {gather_timeout} / {name} tokens resolve at render
    time — same shape as the retired _sync_audio_fields produced).

    Idempotent: skips rows where {audio_col} is already populated, so
    running against a normal-path upgrade is a no-op.
    """
    if not _column_exists(cr, 'connect_callout', text_col):
        return 0
    if not _column_exists(cr, 'connect_callout', audio_col):
        # Can't wire the m2o — defensive no-op.
        return 0

    cr.execute(f"""
        SELECT id, name, {text_col}
          FROM connect_callout
         WHERE {text_col} IS NOT NULL
           AND {text_col} != ''
           AND {audio_col} IS NULL
    """)
    rows = cr.fetchall()
    if not rows:
        return 0

    Audio = env['connect.audio'].sudo()
    Settings = env['connect.settings'].sudo()
    source, voice = Settings.get_default_audio_source()
    voice_id = voice.id if voice else False
    model = env['ir.model'].sudo().search(
        [('model', '=', 'connect.callout')], limit=1)

    count = 0
    for callout_id, callout_name, text in rows:
        audio = Audio.create({
            'name': f'{callout_name or "Callout"} {text_col}',
            'source': source,
            'voice_id': voice_id,
            'static_text': text,
            'is_dynamic': True,
            'model_id': model.id,
        })
        cr.execute(
            f'UPDATE connect_callout SET {audio_col} = %s WHERE id = %s',
            (audio.id, callout_id))
        count += 1
    logger.info(
        'connect_callout: leapfrog backfill materialised %d %s value(s) '
        'into connect.audio / %s.', count, text_col, audio_col)
    return count


def migrate(cr, version):
    # Step 1: rename after_choice_* -> closing_*
    for old, new in (('after_choice_message', 'closing_message'),
                     ('after_choice_audio_id', 'closing_audio_id')):
        if _column_exists(cr, 'connect_callout', old):
            if _column_exists(cr, 'connect_callout', new):
                # Unusual state — both columns exist. Prefer operator data
                # in the old column (new was never populated). Overwrite
                # then drop old.
                cr.execute(f'UPDATE connect_callout SET {new} = {old} '
                           f'WHERE {new} IS NULL AND {old} IS NOT NULL')
                cr.execute(f'ALTER TABLE connect_callout DROP COLUMN {old}')
                logger.info('connect_callout: merged + dropped %s into %s.',
                            old, new)
            else:
                cr.execute(
                    f'ALTER TABLE connect_callout RENAME COLUMN {old} TO {new}')
                logger.info('connect_callout: renamed %s -> %s.', old, new)

    # Step 2: backfill leapfrog text before columns disappear.
    env = api.Environment(cr, SUPERUSER_ID, {})
    _backfill_text_to_audio(cr, env, 'prompt_message', 'prompt_audio_id')
    _backfill_text_to_audio(cr, env, 'closing_message', 'closing_audio_id')

    # Step 3: drop retired text columns.
    for col in ('prompt_message', 'closing_message'):
        if _column_exists(cr, 'connect_callout', col):
            cr.execute(f'ALTER TABLE connect_callout DROP COLUMN {col}')
            logger.info('connect_callout: dropped legacy text column %s.', col)

    # Step 4: drop invalid_input_* (dead code retired in this release).
    for col in ('invalid_input_message', 'invalid_input_audio_id'):
        if _column_exists(cr, 'connect_callout', col):
            cr.execute(f'ALTER TABLE connect_callout DROP COLUMN {col}')
            logger.info('connect_callout: dropped retired column %s.', col)
