# -*- coding: utf-8 -*-
"""Every call, chat and text task taken before the queue named its carrier went through
Twilio: point those tasks at the Twilio connection."""

import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    cr.execute("SELECT id FROM connect_tool WHERE adapter = 'twilio' ORDER BY id LIMIT 1")
    row = cr.fetchone()
    if not row:
        return
    cr.execute(
        """
        UPDATE connect_task
           SET tool_id = %s, provider = 'twilio'
         WHERE tool_id IS NULL AND task_channel IN ('voice', 'chat', 'sms')
        """, [row[0]])
    _logger.info('tasks pointed at the Twilio connection: %s', cr.rowcount)
