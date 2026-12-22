# -*- coding: utf-8 -*-

import logging

from odoo import models

_logger = logging.getLogger(__name__)


class ConnectSupervisorAudit(models.Model):
    _inherit = 'connect.supervisor.audit'

    def _close_side_channel(self):
        """Delete the chat-coach side Conversation so it does not linger in
        the Twilio console."""
        for rec in self:
            try:
                client = self.env['connect.settings'].sudo().get_client()
                client.conversations.v1.conversations(
                    rec.side_conversation_sid).delete()
            except Exception:
                _logger.warning(
                    '[supervisor] event=side_conversation_delete_failed '
                    'audit_id=%s side_sid=%s',
                    rec.id, rec.side_conversation_sid)
        return True
