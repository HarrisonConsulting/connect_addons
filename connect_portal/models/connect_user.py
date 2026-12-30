# -*- coding: utf-8 -*-
from odoo import Command, api, fields, models


class ConnectUser(models.Model):
    _inherit = 'connect.user'

    # Relax the share=False UI filter so a portal (share=True) user can be
    # linked to a telephony identity. A Many2one domain is a UI filter, not an
    # ORM constraint; the real boundary stays in the groups + record rules.
    user = fields.Many2one('res.users', domain=[])

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        # Core connect.user does not invoke manage_group on create: its
        # group-assigning create/write overrides are shadowed by later
        # same-name methods in the same class. So assign the portal group
        # explicitly for external agents — linking a share user must reliably
        # grant portal access. Internal users are untouched (core behavior).
        for rec in records:
            if rec.user and rec.user.share:
                rec.manage_group('add')
        return records

    def write(self, vals):
        old_users = {rec.id: rec.user for rec in self} if 'user' in vals else {}
        res = super().write(vals)
        if 'user' in vals:
            group = self.env.ref('connect_portal.group_connect_portal_agent')
            for rec in self:
                old = old_users.get(rec.id)
                # Re-linked away from a share user who no longer backs any
                # connect.user: drop them from the portal group so access does
                # not linger (core's remove path is dead — shadowed write).
                if old and old != rec.user and old.share and not self.search_count(
                        [('user', '=', old.id)]):
                    group.with_context(install_mode=True).write(
                        {'user_ids': [Command.unlink(old.id)]})
                if rec.user and rec.user.share:
                    rec.manage_group('add')
        return res

    def manage_group(self, action='add'):
        """Branch group assignment by user type.

        Core ``manage_group`` adds the linked res.users to
        ``group_connect_user`` / ``group_connect_admin``. For a portal (share)
        user we instead grant ``group_connect_portal_agent`` so external agents
        never land in the internal Connect groups. This is one decision keyed
        on ``user.share``, not a parallel code path (AP-002): internal users
        keep core behavior byte-for-byte.
        """
        if self.user and self.user.share:
            group = self.env.ref('connect_portal.group_connect_portal_agent')
            if action == 'add':
                group.write({'user_ids': [Command.link(self.user.id)]})
            else:
                group.with_context(install_mode=True).write(
                    {'user_ids': [Command.unlink(self.user.id)]})
            return
        return super().manage_group(action)

    @api.model
    def _can_issue_client_token(self):
        """Also an active portal agent whose telephony record is not archived.

        A provider that checks the Connect groups itself, as VoiceTel does before
        it answers with a line's SIP password, gives a portal agent no phone.
        """
        user = self.env.user
        return super()._can_issue_client_token() or bool(
            user.active and user.has_group('connect_portal.group_connect_portal_agent')
            and self.env['connect.agent'].sudo().search_count([
                ('user_id', '=', user.id), ('is_portal', '=', True),
                ('connect_user_id.active', '=', True)], limit=1))
