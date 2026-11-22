# -*- coding: utf-8 -*-
from odoo import fields, models


class SmsSms(models.Model):
    _inherit = 'sms.sms'

    failure_type = fields.Selection(
        selection_add=[('sms_contact_refused', 'Refused by the contact gate')],
        ondelete={'sms_contact_refused': 'set null'})
