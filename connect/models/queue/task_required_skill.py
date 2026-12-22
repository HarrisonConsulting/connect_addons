# -*- coding: utf-8 -*-
"""connect.task.required.skill — per-task skill requirement.

Mirror of `connect.queue.required.skill` (queue-level defaults). Tasks
inherit the queue's required skills at creation time and may add more.
Dispatcher consumes (skill_id, level_min) for the eligibility filter.
"""

from odoo import fields, models


class ConnectTaskRequiredSkill(models.Model):
    _name = 'connect.task.required.skill'
    _description = 'Task Required Skill'
    _order = 'task_id, skill_id'

    task_id = fields.Many2one(
        'connect.task', required=True, ondelete='cascade', index=True,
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
        help='Agent must hold this skill at this level or higher to be '
             'eligible. Lex comparison on single digits matches the '
             '`connect.agent.skill.level` selection.',
    )

    _uniq = models.Constraint(
        'UNIQUE(task_id, skill_id)',
        'One row per (task, skill).',
    )
