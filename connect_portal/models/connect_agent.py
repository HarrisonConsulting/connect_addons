# -*- coding: utf-8 -*-
from odoo import fields, models


class ConnectAgent(models.Model):
    _inherit = 'connect.agent'

    is_portal = fields.Boolean(
        string='Portal Agent', default=False, index=True,
        help='Flags that this agent is an external portal provider (authenticated via portal sharing). Used to filter reporting, UI forms, and routing priorities.',
    )
