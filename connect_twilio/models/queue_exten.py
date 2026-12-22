# -*- coding: utf-8 -*-

import logging

from odoo import fields, models

logger = logging.getLogger(__name__)


class Exten(models.Model):
    _inherit = 'connect.twilio.exten'

    # Odoo 19 Pitfall #9 — selection_add must declare
    # ondelete semantics. 'set null' is the safest default for a
    # reference field; the parent record can always be re-pointed.
    dst = fields.Reference(
        selection_add=[('connect.queue', 'Queue')],
        ondelete={'connect.queue': 'set null'},
    )
