"""File the voicemails of the last 90 days that never had a stage. Sends nothing.

Those of the last week go to the first stage, for someone to hear. Older ones go
to Completed, where they stay listed and can be moved back. Running it again
changes nothing.
"""

import logging
from datetime import timedelta

from odoo import SUPERUSER_ID, api, fields

_logger = logging.getLogger(__name__)

FILED = timedelta(days=90)
WAITING = timedelta(days=7)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {
        'active_test': False, 'tracking_disable': True, 'mail_notrack': True})
    now = fields.Datetime.now()
    filed = env['connect.call']._file_voicemail_backlog(now - FILED, handled_before=now - WAITING)
    _logger.info('%s voicemails of the last %s days filed', filed, FILED.days)
