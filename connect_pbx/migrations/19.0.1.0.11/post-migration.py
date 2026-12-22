"""File the voicemails that arrived while arrival filing was missing (NG go-live 2026-11-20)."""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)

CUTOFF = '2026-11-20 00:00:00'  # UTC


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {'tracking_disable': True, 'mail_notrack': True})
    n = env['connect.call']._file_voicemail_backlog(CUTOFF)
    _logger.info('Voicemail backlog: %s calls filed since %s', n, CUTOFF)
