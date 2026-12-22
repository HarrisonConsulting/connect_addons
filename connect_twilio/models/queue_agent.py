# -*- coding: utf-8 -*-

from odoo import api, fields, models


class ConnectAgent(models.Model):
    _inherit = 'connect.agent'

    username = fields.Char(related='connect_user_id.username')

    @api.depends('connect_user_id.username', 'connect_user_id.twilio_exten_number')
    def _compute_display_name(self):
        for rec in self:
            u = rec.connect_user_id
            if not u:
                rec.display_name = ''
                continue
            if u.twilio_exten_number:
                rec.display_name = f'{u.username} ({u.twilio_exten_number})'
            else:
                rec.display_name = u.username or ''
