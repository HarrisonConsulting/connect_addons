# -*- coding: utf-8 -*-
from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    # Here and not with the other Connect EE boxes, because community code does
    # not name this provider. It shows once this module is installed.
    module_connect_apidaze = fields.Boolean(
        string='APIdaze',
        help='Calls through an APIdaze plan from your phone service provider.')
