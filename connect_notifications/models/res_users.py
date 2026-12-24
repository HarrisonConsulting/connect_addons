from odoo import fields, models


class ResUsers(models.Model):
    _inherit = 'res.users'

    connect_notify_text = fields.Selection(
        [
            ('never', 'Never'),
            ('direct', 'Direct messages and mentions'),
            ('all', 'Every notification'),
        ],
        string='Text Me',
        default='never',
        required=True,
        help='Which of your Odoo notifications are also sent to you as a text '
             'message. Direct messages and mentions covers conversations with '
             'you and messages that name you. Your inbox and email settings are '
             'not changed.')
    connect_notify_text_number = fields.Char(
        string='Text To',
        help='The phone number your texts are sent to. Leave it empty to use '
             'the phone number on your contact.')
    connect_notify_text_calendar = fields.Boolean(
        string='Text My Reminders',
        help='Also text you the reminders of calendar events you attend.')

    @property
    def SELF_READABLE_FIELDS(self):
        return super().SELF_READABLE_FIELDS + [
            'connect_notify_text',
            'connect_notify_text_number',
            'connect_notify_text_calendar',
        ]

    @property
    def SELF_WRITEABLE_FIELDS(self):
        return super().SELF_WRITEABLE_FIELDS + [
            'connect_notify_text',
            'connect_notify_text_number',
            'connect_notify_text_calendar',
        ]

    def _connect_notify_number(self):
        """The number this user's texts go to, or an empty string."""
        self.ensure_one()
        number = self.sudo().connect_notify_text_number or self.sudo().partner_id.phone
        return (number or '').strip()
