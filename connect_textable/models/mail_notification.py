from odoo import fields, models


class MailNotification(models.Model):
    _inherit = 'mail.notification'

    failure_type = fields.Selection(
        selection_add=[('sms_blacklist', 'Blacklisted')],
        help='Why the notification failed. A text to a number on the phone '
             'blacklist is refused with "Blacklisted".',
    )
