# -*- coding: utf-8 -*-
"""Pre-migrate for 19.0.1.5.0: rename prompt_audio_id -> message_audio_id.

The field's semantics generalise: when gather_input is True it functions
as a prompt (audio before a Gather window); when False it's an
announcement (one-shot audio before hangup). The old name locked the
concept to the gather case. Renaming to message_audio_id at the column
level keeps the DB and the model in sync, and the form view carries two
conditional labels (Prompt Audio / Announcement Audio) so operators see
the specialised term matching their context.

Guarded on column existence so re-runs and fresh installs don't error.
If both columns somehow exist (operator hand-created the new column,
unlikely), prefer the old column's data, merge into new, drop old.
"""

import logging

logger = logging.getLogger(__name__)


def _column_exists(cr, table, column):
    cr.execute("""
        SELECT 1 FROM information_schema.columns
         WHERE table_name = %s AND column_name = %s
    """, (table, column))
    return bool(cr.fetchone())


def migrate(cr, version):
    if not _column_exists(cr, 'connect_callout', 'prompt_audio_id'):
        logger.info('connect_callout.prompt_audio_id already absent; '
                    'rename skipped.')
        return
    if _column_exists(cr, 'connect_callout', 'message_audio_id'):
        # Both columns exist — carry old -> new, then drop old.
        cr.execute(
            'UPDATE connect_callout SET message_audio_id = prompt_audio_id '
            'WHERE message_audio_id IS NULL AND prompt_audio_id IS NOT NULL')
        cr.execute('ALTER TABLE connect_callout DROP COLUMN prompt_audio_id')
        logger.info('connect_callout: merged + dropped prompt_audio_id '
                    'into message_audio_id.')
        return
    cr.execute(
        'ALTER TABLE connect_callout '
        'RENAME COLUMN prompt_audio_id TO message_audio_id')
    logger.info('connect_callout: renamed prompt_audio_id -> '
                'message_audio_id.')
