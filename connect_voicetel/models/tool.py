# -*- coding: utf-8 -*-
from odoo import api, fields, models


class Tool(models.Model):
    _inherit = 'connect.tool'

    adapter = fields.Selection(
        selection_add=[('voicetel', 'VoiceTel')],
        ondelete={'voicetel': 'set null'},
    )

    @api.model
    def _voicetel_system(self):
        """This database's VoiceTel tool. It has one account, shared by all its companies."""
        return self.sudo().search([('adapter', '=', 'voicetel')], order='id', limit=1)
