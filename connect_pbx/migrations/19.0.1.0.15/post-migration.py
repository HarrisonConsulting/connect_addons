"""Refresh conversation previews so media-only conversations show their media label."""

from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {'tracking_disable': True, 'mail_notrack': True})
    conversations = env['connect.conversation'].with_context(active_test=False).search(
        [('message_ids', '!=', False), ('last_message_body', '=', False)])
    conversations._compute_last_message()
