# -*- coding: utf-8 -*-
from odoo import api, fields, models


class ConnectCall(models.Model):
    _name = 'connect.call'
    _inherit = ['connect.call', 'portal.scope.mixin']

    # Permit portal (share=True) agents as voicemail assignees. UI filter only.
    voicemail_assignee_ids = fields.Many2many(domain=[])

    @api.model
    def _portal_base_domain(self):
        """Scope portal voicemail reads to the agent's member boxes.

        Consumed by the voicemail list/serve routes via the
        portal.scope.mixin helpers.
        """
        return [('voicemail_box_id.member_ids', 'in', [self.env.user.id])]
