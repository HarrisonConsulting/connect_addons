from odoo import fields, models


class ResCompany(models.Model):
    _inherit = 'res.company'

    connect_notify_text_sender = fields.Char(
        string='Notification Sender',
        help='The number notification texts are sent from. It must be a number '
             'your messaging carrier lets Odoo send from. Nothing is sent while '
             'this is empty.')
