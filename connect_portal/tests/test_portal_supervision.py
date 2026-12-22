# -*- coding: utf-8 -*-
"""connect_portal supervision test.

Portal agents are ordinary connect.agent rows (is_portal=True) and must be
covered by the existing team-scoped supervisor record rules with no special
casing. A team-scoped supervisor should see a portal agent in their team and
not one outside it — exactly as for internal agents.
"""

from odoo import Command
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPortalSupervision(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({'friendly_name': 'Sup Domain', 'subdomain': 'supdom'})
        cls.team = cls.env['connect.team'].create({'name': 'Team Alpha'})
        cls.other_team = cls.env['connect.team'].create({'name': 'Team Beta'})

        # A team-scoped supervisor over Team Alpha. Setting supervisor_ids
        # triggers the derived-group reconcile (_recompute_team_scope_groups),
        # landing them in group_connect_supervisor_scoped.
        cls.supervisor = cls.env['res.users'].create({
            'name': 'Supervisor', 'login': 'supervisor@example.com',
            'group_ids': [Command.link(
                cls.env.ref('connect_enqueue.group_connect_supervisor').id)],
        })
        cls.team.write({'supervisor_ids': [Command.link(cls.supervisor.id)]})

        cls.agent_in_team = cls._make_portal_agent('paA', cls.team)
        cls.agent_other_team = cls._make_portal_agent('paB', cls.other_team)

    @classmethod
    def _make_portal_agent(cls, username, team):
        user = cls.env['res.users'].create({
            'name': username, 'login': f'{username}@example.com',
            'group_ids': [Command.link(cls.env.ref('base.group_portal').id)],
        })
        cuser = cls.env['connect.user'].with_context(no_twilio_create=True).create(
            {'username': username, 'domain': cls.domain.id, 'user': user.id})
        return cls.env['connect.agent'].create({
            'connect_user_id': cuser.id,
            'is_portal': True,
            'team_ids': [Command.set([team.id])],
        })

    def test_supervisor_is_team_scoped(self):
        self.assertIn(
            self.env.ref('connect_enqueue.group_connect_supervisor_scoped'),
            self.supervisor.all_group_ids,
            'supervisor with a team should land in the scoped derived group')

    def test_scoped_supervisor_sees_portal_agent_in_their_team(self):
        visible = self.env['connect.agent'].with_user(self.supervisor).search([])
        self.assertIn(self.agent_in_team, visible,
                      'portal agent in the supervisor\'s team is visible')
        self.assertNotIn(self.agent_other_team, visible,
                         'portal agent outside the team stays scoped out')

    def test_portal_agents_are_flagged(self):
        self.assertTrue(self.agent_in_team.is_portal)
        self.assertTrue(self.agent_other_team.is_portal)
