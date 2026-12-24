from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    connect_notify_text_sender = fields.Char(
        related='company_id.connect_notify_text_sender',
        readonly=False)
