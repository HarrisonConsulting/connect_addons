# -*- coding: utf-8 -*-
"""connect_portal provisioning tests.

The invite wizard must turn a contact into a working, seat-free external
agent end to end: a share portal user (no base.group_user) in the portal
group, a telephony identity, an agent flagged is_portal, queue/skill/capacity
wiring, and voicemail-box membership.
"""

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPortalProvisioning(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({'friendly_name': 'Prov Domain', 'subdomain': 'provdom'})
        cls.partner = cls.env['res.partner'].create({
            'name': 'External Agent', 'email': 'extagent@example.com'})
        cls.queue = cls.env['connect.queue'].create({'name': 'Support Queue'})
        cls.skill = cls.env['connect.skill'].create(
            {'name': 'Spanish', 'code': 'spanish'})
        cls.team = cls.env['connect.team'].create({'name': 'Offshore'})

    def _run_wizard(self, **overrides):
        vals = {
            'partner_id': self.partner.id,
            'email': 'extagent@example.com',
            'domain_id': self.domain.id,
            'username': 'extagent',
            'queue_ids': [Command.set(self.queue.ids)],
            'skill_ids': [Command.set(self.skill.ids)],
            'team_id': self.team.id,
            'cap_voice': 1,
            'cap_chat': 2,
        }
        vals.update(overrides)
        wizard = self.env['connect.portal.agent.invite'].with_context(
            no_twilio_create=True).create(vals)
        wizard.action_invite()
        return wizard

    def test_provision_creates_seatless_portal_agent(self):
        self._run_wizard()
        user = self.partner.user_ids[:1]
        self.assertTrue(user, 'a portal user was created for the contact')
        self.assertTrue(user.share, 'portal user is a share user (no seat)')
        self.assertFalse(user.has_group('base.group_user'),
                         'portal agent must not become an internal user')
        self.assertTrue(user.has_group(
            'connect_portal.group_connect_portal_agent'))

        cuser = self.env['connect.user'].search([('user', '=', user.id)])
        self.assertTrue(cuser, 'telephony identity created')
        agent = self.env['connect.agent'].search([('user_id', '=', user.id)])
        self.assertTrue(agent, 'agent created')
        self.assertTrue(agent.is_portal)

        self.assertIn(self.queue, agent.queue_ids.queue_id)
        self.assertIn(self.skill, agent.skill_ids.skill_id)
        self.assertIn(self.team, agent.team_ids)

        caps = {c.channel: c.max_concurrent for c in agent.channel_capacity_ids}
        self.assertEqual(caps.get('voice'), 1)
        self.assertEqual(caps.get('chat'), 2)
        self.assertNotIn('email', caps, 'zero-capacity channels are not created')
        self.assertNotIn('sms', caps)

        self.assertTrue(cuser.voicemail_box_id)
        self.assertEqual(cuser.voicemail_box_id.member_ids, user)

        self.assertTrue(user._can_access_connect_portal(),
                        'provisioned agent passes the portal access gate')

    def test_no_box_is_made_when_the_option_is_clear(self):
        boxes = self.env['connect.voicemail_box'].search_count([])
        self._run_wizard(create_voicemail_box=False)
        cuser = self.env['connect.user'].search([('user', '=', self.partner.user_ids.id)])
        self.assertTrue(cuser)
        self.assertFalse(cuser.voicemail_box_id)
        self.assertEqual(self.env['connect.voicemail_box'].search_count([]), boxes)

    def test_invite_refuses_existing_internal_user(self):
        """A contact that already has an internal user can't be turned into a
        seat-free portal agent (would burn a seat / grant backend access)."""
        internal = self.env['res.users'].create({
            'name': 'Internal Person',
            'login': 'internalperson@example.com',
        })
        self.assertFalse(internal.share)
        with self.assertRaises(UserError):
            self._run_wizard(
                partner_id=internal.partner_id.id,
                email='internalperson@example.com',
                username='internalperson')

    def test_username_suggester_is_alphanumeric(self):
        wizard = self.env['connect.portal.agent.invite'].new(
            {'partner_id': self.partner.id})
        wizard._onchange_partner_id()
        self.assertTrue(wizard.username)
        self.assertTrue(wizard.username.isalnum())
        self.assertEqual(wizard.email, 'extagent@example.com')
