# -*- coding: utf-8 -*-
"""Every call, chat and text task, and every campaign, made before the queue
and campaign engines named their carrier went through Twilio: point them at
the Twilio connection, creating it when the database has none, so a second
carrier installed later never takes them over."""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    cr.execute(
        "SELECT 1 FROM connect_task WHERE tool_id IS NULL"
        " AND task_channel IN ('voice', 'chat', 'sms') LIMIT 1")
    untagged_tasks = bool(cr.fetchone())
    cr.execute("SELECT 1 FROM connect_callout WHERE tool_id IS NULL LIMIT 1")
    untagged_callouts = bool(cr.fetchone())
    if not (untagged_tasks or untagged_callouts):
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    tool = env['connect.tool'].with_context(active_test=False).search(
        [('adapter', '=', 'twilio')], order='id', limit=1)
    if not tool:
        tool = env['connect.tool'].create({'name': 'Twilio', 'adapter': 'twilio'})
        _logger.info('created the Twilio connection id=%s', tool.id)
    cr.execute(
        """
        UPDATE connect_task
           SET tool_id = %s, provider = 'twilio'
         WHERE tool_id IS NULL AND task_channel IN ('voice', 'chat', 'sms')
        """, [tool.id])
    _logger.info('tasks pointed at the Twilio connection: %s', cr.rowcount)
    cr.execute(
        "UPDATE connect_callout SET tool_id = %s WHERE tool_id IS NULL", [tool.id])
    _logger.info('campaigns pointed at the Twilio connection: %s', cr.rowcount)
