# -*- coding: utf-8 -*-
"""Post-migrate for 19.0.1.4.2: unconditional reachability refresh.

Belt-and-suspenders pass that recomputes the audio reference map and
re-walks the reachability BFS. Idempotent — a no-op on an already-current
instance, and a rescue pass for any instance that ended up with stale
reachability state (missed refresh in an earlier migration,
non-transactional DB edits, interrupted queue_job runs, etc.).

Why explicit here: users who deployed 19.0.1.2.0 or 1.3.0 without ever
touching 1.4.0 had their audios created without a reachability refresh
(original 1.2.0 post-migrate didn't run one). Moving directly to 1.4.1
triggered 1.4.0's post-migrate, which refreshed them — but a user
already on 1.4.0 upgrading to 1.4.1 ran no migration at all and kept
any stale state. This file ensures a full sweep happens on the bump to
1.4.2 regardless of starting version.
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
    logger.info('19.0.1.4.2: refreshed audio references + reachability '
                'for %d audio(s).', len(audios))
