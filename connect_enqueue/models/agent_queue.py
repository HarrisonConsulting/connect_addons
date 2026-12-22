# -*- coding: utf-8 -*-
"""connect.agent.queue — unified agent-queue assignment.

Replaces both `connect.queue.agents` M2M and the existing
`connect.queue.agent` through-model. The dispatcher reads from this single
source of truth.
"""

from odoo import fields, models


class ConnectAgentQueue(models.Model):
    _name = 'connect.agent.queue'
    _description = 'Agent Queue Assignment'
    _order = 'queue_id, weight desc, id'
    _rec_name = 'agent_id'

    agent_id = fields.Many2one(
        'connect.agent', required=True, ondelete='cascade', index=True,
        help='Agent assigned to the queue.',
    )
    queue_id = fields.Many2one(
        'connect.queue', required=True, ondelete='cascade', index=True,
        help='Queue this agent is assigned to.',
    )

    weight = fields.Integer(
        default=10,
        help='Higher weight = higher priority for receiving calls in '
             'weighted strategy.',
    )
    is_preferred = fields.Boolean(
        default=False,
        help='Preferred agents are tried first in weighted strategy '
             'before falling through to other agents by weight order.',
    )
    skill_attributes = fields.Json(
        default=lambda self: {},
        help='Per-assignment skill attributes consumed by the dispatcher.',
    )

    enabled = fields.Boolean(
        default=True,
        help='When False, this assignment is inactive (the dispatcher '
             'skips it without removing the row).',
    )
    enabled_since = fields.Datetime(
        default=fields.Datetime.now,
        help='When this assignment was last enabled. For tenure / fairness reporting.',
    )

    _unique_agent_queue = models.Constraint(
        'UNIQUE(agent_id, queue_id)',
        'An agent can be assigned to a queue only once.',
    )
