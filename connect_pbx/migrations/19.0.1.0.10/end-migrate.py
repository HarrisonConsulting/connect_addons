"""Thread the messages no conversation holds, on every provider's lines.

Messages stopped being threaded when they were recorded. This puts each one
in the conversation of its line and other party, puts the line first on the
conversations that held it second, and names each conversation's provider.
It runs at the end of the update, once every provider module is loaded, so
each one's lines are known.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)

BATCH = 500


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {'active_test': False})
    Message = env['connect.message']
    Conversation = env['connect.conversation']
    lines = Message._own_lines()

    swapped = 0
    for conversation in Conversation.search([]):
        if conversation.phone_b in lines and conversation.phone_a not in lines:
            conversation.write({'phone_a': conversation.phone_b, 'phone_b': conversation.phone_a})
            swapped += 1
        provider = lines.get(conversation.phone_a)
        if provider and not conversation.provider:
            conversation.provider = provider

    ids = Message.search([('conversation_id', '=', False)], order='id').ids
    for start in range(0, len(ids), BATCH):
        Message.browse(ids[start:start + BATCH])._link_conversation(lines)
        env.flush_all()
        env.invalidate_all()
    linked = Message.search_count([('id', 'in', ids), ('conversation_id', '!=', False)])
    _logger.info(
        'Conversations: %s line numbers known, %s conversations turned to put the line first, '
        '%s of %s unthreaded messages threaded', len(lines), swapped, linked, len(ids))
