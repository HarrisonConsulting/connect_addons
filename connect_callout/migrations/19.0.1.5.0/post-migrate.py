# -*- coding: utf-8 -*-
"""Post-migrate for 19.0.1.5.0: refresh references after column rename.

The pre-migrate's raw ALTER bypasses the referrer mixin, so the per-
audio reference map can be stale for any audio that was only reached
through the renamed column. Rebuild references + reachability.
"""

import logging

from odoo import api, SUPERUSER_ID

logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    audios = env['connect.audio'].sudo().search([])
    if audios:
        audios._refresh_references()
    env['connect.audio'].sudo()._refresh_reachability()
    logger.info('19.0.1.5.0: refreshed audio references + reachability '
                'after prompt_audio_id -> message_audio_id rename.')
