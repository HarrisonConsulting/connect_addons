# -*- coding: utf-8 -*-
"""connect.agent.channel.capacity — per-channel concurrency through-model.

Replaces a flat max_concurrent_tasks int on the agent with a row-per-channel
model. Dispatch aggregates (SUM(max_concurrent) GROUP BY channel) need
indexes; admin UX is cleaner; adding a new channel is a seed row rather
than a schema migration.

Precedent: /mnt/19/odoo/addons/im_livechat/models/im_livechat_channel.py:54-85
(per-channel max_sessions + CHECK constraint).
"""

from odoo import fields, models


class ConnectAgentChannelCapacity(models.Model):
    _name = 'connect.agent.channel.capacity'
    _description = 'Agent Per-Channel Concurrency'
    _order = 'agent_id, channel'

    agent_id = fields.Many2one(
        'connect.agent', required=True, ondelete='cascade', index=True,
        help='Agent owning this capacity row.',
    )
    channel = fields.Selection(
        [('voice', 'Voice'),
         ('chat', 'Chat'),
         ('email', 'Email'),
         ('sms', 'SMS')],
        required=True,
        help='Task channel.',
    )
    max_concurrent = fields.Integer(
        default=1, required=True,
        help='Maximum simultaneous active tasks on this channel. '
             'Dispatcher admits a task only if current load on channel '
             '< max_concurrent.',
    )

    _agent_channel_uniq = models.Constraint(
        'UNIQUE(agent_id, channel)',
        'An agent has one capacity row per channel.',
    )
    _max_concurrent_nonneg = models.Constraint(
        'CHECK(max_concurrent >= 0)',
        'Capacity must be non-negative (0 = disabled for this channel).',
    )
