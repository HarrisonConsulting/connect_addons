"""Post-migrate: backfill connect.audio rows for existing callouts so their
prompt/invalid_input/after_choice messages flow through the new dynamic audio
pipeline. Lazy: just runs _sync_audio_fields on every callout — that creates
the audio rows, sets is_dynamic=True against connect.callout, and schedules
queue_job pre-warm.

On a leapfrog from <=19.0.1.1.0 straight to 19.0.1.4.0+, the Text fields
+ _sync_audio_fields were retired by 19.0.1.4.0 — this script has nothing
left to do. The 19.0.1.4.0 pre-migrate does an inline backfill before
dropping the columns so no data is lost; we just skip cleanly here.
"""

import logging

logger = logging.getLogger(__name__)


def migrate(cr, version):
    try:
        from odoo import api, SUPERUSER_ID
        env = api.Environment(cr, SUPERUSER_ID, {})
        Callout = env['connect.callout']
        sync = hasattr(Callout, '_sync_audio_fields')
        if sync:
            callouts = Callout.search([])
            callouts._sync_audio_fields()
            logger.info('Re-synced %d callouts for new dynamic audio.',
                        len(callouts))
        else:
            logger.info(
                'Skipping 19.0.1.2.0 re-sync: _sync_audio_fields retired in '
                '19.0.1.4.0. Backfill handled by 19.0.1.4.0 pre-migrate.')
        # Always refresh references + reachability after a text-to-audio
        # conversion, whether _sync_audio_fields ran here or the backfill
        # happened in a later pre-migrate. Original 19.0.1.2.0 shipped
        # without this step, which left operators on 1.2.0 or 1.3.0 with
        # stale "not reachable" badges on live callout prompts until they
        # moved to 1.4.0+. Adding it here closes that window for any future
        # upgrade that replays 19.0.1.2.0 (e.g. post-restore re-init).
        audios = env['connect.audio'].sudo().search([])
        if audios:
            audios._refresh_references()
        env['connect.audio'].sudo()._refresh_reachability()
        logger.info('Refreshed audio references + reachability '
                    '(19.0.1.2.0 post-migrate).')
    except Exception as e:
        logger.warning('Callout post-migrate re-sync skipped: %s', e)
