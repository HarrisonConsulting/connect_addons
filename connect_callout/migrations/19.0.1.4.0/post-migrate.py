# -*- coding: utf-8 -*-
"""Post-migrate for 19.0.1.4.0.

Refresh the audio reference graph + BFS reachability. The pre-migrate's
raw column renames bypass the referrer mixin, so both maps can be stale
for callouts whose audio m2os moved from after_choice_* to closing_*.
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
    logger.info('Refreshed audio references + reachability after 19.0.1.4.0.')
