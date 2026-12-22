# -*- coding: utf-8 -*-
import logging

from odoo import models

_logger = logging.getLogger(__name__)


class ResUsers(models.Model):
    _inherit = 'res.users'

    def _can_access_connect_portal(self):
        """Single source of truth for who may use the Connect Portal.

        True when the user is in ``group_connect_portal_agent`` *and* has a
        linked ``connect.agent``. Both conditions matter: the group is the
        security boundary, the agent is what makes them a working agent. Used
        by the controller gate and the dropdown-visibility check alike.

        The group is auto-managed by ``connect.user.manage_group()``; a user in
        the group with no linked agent is a provisioning mistake (e.g. the group
        was hand-assigned, bypassing the invite wizard). We log that case so the
        otherwise-silent denial is debuggable - see docs/ONBOARDING.md.
        """
        self.ensure_one()
        if not self.has_group('connect_portal.group_connect_portal_agent'):
            return False
        agent = self.env['connect.agent'].sudo().search(
            [('user_id', '=', self.id)], limit=1)
        if not agent:
            _logger.info(
                "User %s (login=%s) is in group_connect_portal_agent but has no "
                "linked connect.agent - portal access denied. Provision through "
                "the Invite Portal Agent wizard rather than assigning the group "
                "by hand. See connect_portal/docs/ONBOARDING.md.",
                self.id, self.login)
        return bool(agent)
