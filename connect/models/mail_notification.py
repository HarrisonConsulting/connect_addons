# -*- coding: utf-8 -*-
from odoo import fields, models


class MailNotification(models.Model):
    _inherit = 'mail.notification'

    failure_type = fields.Selection(
        selection_add=[('sms_contact_refused', 'Refused by the contact gate'), ('sms_optout', 'Opted Out')],
        ondelete={'sms_contact_refused': 'set null', 'sms_optout': 'set null'})
