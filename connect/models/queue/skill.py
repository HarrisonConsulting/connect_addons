# -*- coding: utf-8 -*-
"""connect.skill — admin-extensible skill catalog.

Skills are deployment-specific; no seed. Admin configures via
views/skill.xml. The dispatcher consumes (skill_id, level)
through `connect.agent.skill` for skill-based routing.
"""

from odoo import fields, models


class ConnectSkill(models.Model):
    _name = 'connect.skill'
    _description = 'Connect Skill'
    _order = 'category, sequence, name'

    name = fields.Char(required=True, translate=True)
    code = fields.Char(
        required=True,
        help='Unique machine code, e.g. "spanish", "billing_tier2".',
    )
    category = fields.Char(
        help='Free-form grouping: "language", "product", "tier".',
    )
    sequence = fields.Integer(
        default=10,
        help='Display ordering inside category.',
    )
    active = fields.Boolean(
        default=True,
        help='Archived skills are excluded from skill-based routing.',
    )
    description = fields.Text(translate=True)

    _code_uniq = models.Constraint(
        'UNIQUE(code)', 'Skill code must be unique.')
