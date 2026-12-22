# -*- coding: utf-8 -*-
"""connect.queue.required.skill — queue-level skill defaults.

Tasks created against a queue inherit these as their required_skill_ids
(the dispatcher looks at task-level requirements; queue-level is a
template).
"""

from odoo import fields, models


class ConnectQueueRequiredSkill(models.Model):
    _name = 'connect.queue.required.skill'
    _description = 'Queue Required Skill'
    _order = 'queue_id, skill_id'

    queue_id = fields.Many2one(
        'connect.queue', required=True, ondelete='cascade', index=True,
    )
    skill_id = fields.Many2one(
        'connect.skill', required=True, ondelete='restrict', index=True,
    )
    level_min = fields.Selection(
        [('1', '1+'),
         ('2', '2+'),
         ('3', '3+'),
         ('4', '4+'),
         ('5', '5')],
        default='3', required=True,
        help='Minimum level an agent must hold for this skill to be '
             'eligible for tasks on this queue.',
    )

    _uniq = models.Constraint(
        'UNIQUE(queue_id, skill_id)',
        'One row per (queue, skill).',
    )
