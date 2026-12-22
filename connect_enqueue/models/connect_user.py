# -*- coding: utf-8 -*-
"""connect.user presence bridge — activity-derived presence fields.

When connect_enqueue is installed, `presence_status` and `dnd_enabled` on
connect.user are non-stored computes derived from the linked agent's current
activity. Community installs without connect_enqueue retain the stored fields
defined in the core module; this override only activates when this module is
present in the database.

The Selection list is inherited from the parent field rather than redeclared,
which suppresses the "overrides existing selection; use selection_add" warning.
"""

from datetime import timedelta

from odoo import api, fields, models


class ConnectUser(models.Model):
    _inherit = 'connect.user'

    presence_status = fields.Selection(
        compute='_compute_presence_from_activity',
        store=False,
        help='Derived from the linked agent\'s current activity category.',
    )
    dnd_enabled = fields.Boolean(
        compute='_compute_presence_from_activity',
        store=False,
        help='True when the agent\'s activity category maps to DND.',
    )

    @api.depends('username')
    def _compute_presence_from_activity(self):
        if not self:
            return
        presence_map = self.env['connect.agent']._PRESENCE_MAP
        agents = self.env['connect.agent'].sudo().search([
            ('connect_user_id', 'in', self.ids),
        ])
        agent_by_user = {a.connect_user_id.id: a for a in agents}
        for user in self:
            agent = agent_by_user.get(user.id)
            if not agent or not agent.activity_id:
                user.presence_status = 'offline'
                user.dnd_enabled = False
                continue
            cat = agent.activity_id.category
            p_status, dnd = presence_map.get(cat, ('offline', False))
            user.presence_status = p_status
            user.dnd_enabled = dnd

    @api.model
    def update_presence(self, status):
        """Heartbeat only — presence_status is computed from agent activity.

        Writing the computed field would fail or no-op; the softphone still
        needs presence_updated so Ready-liveness does not flip a live agent
        Offline. Status changes from the phone are ignored here: the ACD
        owns the agent's activity.
        """
        user = self.sudo().search([('user', '=', self.env.user.id)], limit=1)
        if not user:
            return True
        now = fields.Datetime.now()
        last = user.presence_updated
        heartbeat = self.env['connect.user']._PRESENCE_HEARTBEAT_SECONDS
        if last and (now - last) < timedelta(seconds=heartbeat):
            return True
        user.with_context(skip_sync=True, no_clear_cache=True).write({
            'presence_updated': now,
        })
        return True
