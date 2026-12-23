# -*- coding: utf-8 -*-
"""What a version masked, by record and position. Never what it was."""
from odoo import fields, models


class LearningRedaction(models.Model):
    _name = 'connect.learning.redaction'
    _description = 'Connect classifier redaction'
    _order = 'id desc'

    run_id = fields.Many2one(
        'connect.learning.run', ondelete='set null', index=True, help='Run that applied it.')
    model_id = fields.Many2one(
        'connect.learning.model', ondelete='restrict', index=True,
        help='Version in use when it was applied; empty for rules or a reviewer.')
    source_model = fields.Char(required=True, help='Model of the record masked.')
    source_id = fields.Integer(required=True, index=True, help='Record masked.')
    field = fields.Char(required=True, help='Text field masked.')
    kind = fields.Selection(
        [('pan', 'Card number'), ('pan_partial', 'Partial card number'),
         ('cvc', 'Security code'), ('expiry', 'Expiry date')],
        required=True, help='What was masked.')
    count = fields.Integer(default=1, help='Number of findings of this kind.')
    offsets = fields.Char(help='Character ranges of the labels in the masked text.')
    span_ids = fields.Many2many(
        'connect.recording.span', help='Audio stretches marked for silencing.')
    applied_at = fields.Datetime(default=fields.Datetime.now, help='When it was applied.')
    company_id = fields.Many2one(
        'res.company', default=lambda self: self.env.company, help='Company of the run.')
