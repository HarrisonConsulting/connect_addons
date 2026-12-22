# -*- coding: utf-8 -*-
from odoo import fields, models


class VoicemailBox(models.Model):
    _inherit = 'connect.voicemail_box'

    # Permit portal (share=True) agents as box members. Domain is a UI filter
    # only; box visibility is enforced by the connect.voicemail_box record
    # rule (member-scoped) for the portal group.
    member_ids = fields.Many2many(domain=[])
