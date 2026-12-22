# -*- coding: utf-8 -*-
"""connect.agent.activity.log — full activity history.

Pivot-viewable for utilization/adherence/ACW-disposition reports.
The EXCLUDE constraint enforces the invariant that an agent has at
most one open log row at a time (ended_at IS NULL); this is the DB-side
guarantee that complements set_activity()'s advisory lock.

Precedent: gdo_lab/models/lab_pod.py:143. EXCLUDE constraint requires
btree_gist extension (installed by post_init_hook + migration 1.4.0).
"""

from odoo import _, api, fields, models


class ConnectAgentActivityLog(models.Model):
    _name = 'connect.agent.activity.log'
    _description = 'Agent Activity Log'
    _rec_name = 'name'
    _order = 'started_at desc'

    name = fields.Char(
        compute='_compute_name',
        store=True,
        index=True,
        readonly=True,
    )
    agent_id = fields.Many2one(
        'connect.agent', required=True, ondelete='cascade', index=True,
        help='Agent this log row belongs to.',
    )
    activity_id = fields.Many2one(
        'connect.agent.activity', required=True,
        help='Activity recorded for this interval.',
    )
    reason_id = fields.Many2one(
        'connect.agent.activity.reason',
        help='Reason / disposition code (e.g. ACW disposition).',
    )
    started_at = fields.Datetime(
        required=True, default=fields.Datetime.now, index=True,
        help='When this activity began.',
    )
    ended_at = fields.Datetime(
        index=True,
        help='When this activity ended; NULL while currently in this state.',
    )
    duration_sec = fields.Integer(
        aggregator='sum',
        help='Total seconds spent in this activity. Set on close.',
    )
    source = fields.Selection([
        ('manual', 'Manual'),
        ('auto', 'Auto-transition'),
        ('reconciler', 'Reconciler'),
        ('dispatch', 'Dispatch'),
        ('webhook', 'Webhook'),
        ('migration', 'Migration'),
        ('softphone', 'Softphone'),
        ('supervisor', 'Supervisor'),
        ('system', 'System'),
        ('login', 'Login'),
        ('logout', 'Logout'),
    ], default='manual', required=True,
       help='What triggered this transition. The full selection set includes '
            'all entry points (login/logout, system, softphone, supervisor) '
            'so new triggers can be added without a destructive enum migration.')
    notes = fields.Text(
        help='Free-form annotations (operator notes, error messages).',
    )

    @api.depends('agent_id.display_name', 'activity_id.name', 'started_at')
    def _compute_name(self):
        for rec in self:
            agent_name = rec.agent_id.display_name or _('Agent')
            activity_name = rec.activity_id.name or _('Activity')
            started = (
                fields.Datetime.to_string(rec.started_at)
                if rec.started_at else _('Pending')
            )
            rec.name = _(
                '%(agent)s · %(activity)s · %(started)s',
                agent=agent_name,
                activity=activity_name,
                started=started,
            )

    # Partial UNIQUE index — functionally identical to EXCLUDE
    # (agent_id WITH =) WHERE (...) for single-column equality, but uses
    # plain btree (no btree_gist extension required, so works on Odoo.sh
    # where roles can't CREATE EXTENSION).
    # Precedent: /mnt/odoo/19.0/odoo/addons/product/models/product_product.py:112
    _only_one_open_per_agent = models.UniqueIndex(
        '(agent_id) WHERE ended_at IS NULL',
    )
