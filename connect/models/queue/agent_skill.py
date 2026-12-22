# -*- coding: utf-8 -*-
"""connect.agent.skill — per-agent skill proficiency through-model.

Composite indexes (skill_id, level) and (agent_id, skill_id) support
skill-based dispatch read patterns. Without (skill_id, level) the typical
query devolves to a seq-scan on every dispatch event.

Precedent for composite models.Index:
/mnt/19/odoo/addons/account/models/account_move.py.

Skill level is Selection of '1'..'5' (strings) for clean pivot labels
and lex comparison `level >= '3'` works for single digits.
"""

from odoo import fields, models


class ConnectAgentSkill(models.Model):
    _name = 'connect.agent.skill'
    _description = 'Agent Skill Proficiency'
    _order = 'skill_id, level desc'
    _rec_name = 'skill_id'

    agent_id = fields.Many2one(
        'connect.agent', required=True, ondelete='cascade', index=True,
        help='Agent who holds this skill.',
    )
    skill_id = fields.Many2one(
        'connect.skill', required=True, ondelete='restrict', index=True,
        help='Skill the agent is proficient in.',
    )
    level = fields.Selection(
        [('1', '1 — Trainee'),
         ('2', '2 — Basic'),
         ('3', '3 — Proficient'),
         ('4', '4 — Expert'),
         ('5', '5 — Master')],
        default='3', required=True,
        help='Proficiency level. The dispatcher filters by minimum level '
             '(lex comparison works for single digits).',
    )
    certified_at = fields.Datetime(
        help='When this proficiency was last certified.',
    )
    expires_at = fields.Datetime(
        help='Optional expiry; after this, level is treated as 0 by dispatch.',
    )

    _agent_skill_uniq = models.Constraint(
        'UNIQUE(agent_id, skill_id)',
        'An agent may have only one proficiency row per skill.',
    )
    _skill_level_idx = models.Index('(skill_id, level)')
    _agent_skill_idx = models.Index('(agent_id, skill_id)')
