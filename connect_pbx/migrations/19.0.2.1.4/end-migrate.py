"""Take held texts out of conversations, give conversations their company, and file unfiled voicemails.

It runs at the end of the update, once every provider module is loaded, so each
one's held texts and companies are known. Running it again changes nothing.
"""

import logging

from odoo import SUPERUSER_ID, api
from odoo.fields import Domain

_logger = logging.getLogger(__name__)

BATCH = 500
VOICEMAILS_SINCE = '2026-12-27 00:00:00'  # UTC


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {
        'active_test': False, 'tracking_disable': True, 'mail_notrack': True})
    Message = env['connect.message']
    Conversation = env['connect.conversation']
    held = Message.search(Message._held_domain() & Domain('conversation_id', '!=', False))
    held._leave_conversation()
    ids = Conversation.search([('message_ids', '!=', False)]).ids
    for start in range(0, len(ids), BATCH):
        Conversation.browse(ids[start:start + BATCH])._compute_last_message()
        env.flush_all()
        env.invalidate_all()
    filed = env['connect.call']._file_voicemail_backlog(VOICEMAILS_SINCE)
    _logger.info('%s held texts left their conversations, %s conversations given their company, '
                 '%s voicemails filed since %s', len(held), len(ids), filed, VOICEMAILS_SINCE)
