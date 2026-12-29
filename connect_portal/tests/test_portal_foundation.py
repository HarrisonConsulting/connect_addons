# -*- coding: utf-8 -*-
"""connect_portal foundation tests.

Covers the security boundary and the relaxations that make an external
(share=True) portal user a working Connect agent: domain relaxation, the
access gate, the is_portal flag, the branched group assignment, the widened
token predicate, and record-rule isolation between portal agents.
"""

from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPortalFoundation(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.portal_group = cls.env.ref(
            'connect_portal.group_connect_portal_agent')
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Portal Test Domain',
            'subdomain': 'portaltest',
        })

        # Two distinct external portal users, each made a working agent.
        cls.user_a = cls._make_portal_user('Portal Agent A', 'pa_a@example.com')
        cls.user_b = cls._make_portal_user('Portal Agent B', 'pa_b@example.com')
        cls.agent_a, cls.box_a = cls._make_agent(cls.user_a, 'paagenta')
        cls.agent_b, cls.box_b = cls._make_agent(cls.user_b, 'paagentb')

    @classmethod
    def _make_portal_user(cls, name, login):
        return cls.env['res.users'].create({
            'name': name,
            'login': login,
            'group_ids': [Command.link(cls.env.ref('base.group_portal').id)],
        })

    @classmethod
    def _make_agent(cls, user, username):
        """Create a connect.user with a voicemail box of their own + connect.agent."""
        cuser = cls.env['connect.user'].with_context(no_twilio_create=True).create({
            'username': username,
            'domain': cls.domain.id,
            'user': user.id,
            'sip_enabled': False,
            'client_enabled': True,
            'voicemail_box_id': cls.env['connect.voicemail_box'].create({
                'name': user.name, 'member_ids': [Command.set(user.ids)]}).id,
        })
        agent = cls.env['connect.agent'].create({
            'connect_user_id': cuser.id,
            'is_portal': True,
        })
        return agent, cuser.voicemail_box_id

    # ------------------------------------------------------------------
    # Domain relaxation
    # ------------------------------------------------------------------
    def test_share_domains_relaxed(self):
        """The three share=False UI filters are widened to allow share users."""
        self.assertEqual(self.env['connect.user']._fields['user'].domain, [])
        self.assertEqual(
            self.env['connect.voicemail_box']._fields['member_ids'].domain, [])
        self.assertEqual(
            self.env['connect.call']._fields['voicemail_assignee_ids'].domain, [])

    def test_portal_user_is_share(self):
        self.assertTrue(self.user_a.share)

    # ------------------------------------------------------------------
    # is_portal flag
    # ------------------------------------------------------------------
    def test_is_portal_flag(self):
        self.assertTrue(self.agent_a.is_portal)
        self.assertFalse(
            self.env['connect.agent'].default_get(['is_portal'])['is_portal'])

    # ------------------------------------------------------------------
    # Branched group assignment
    # ------------------------------------------------------------------
    def test_relink_removes_old_user_from_portal_group(self):
        """Re-pointing a connect.user to a different share user drops the
        previous user from the portal group."""
        cuser = self.env['connect.user'].search(
            [('user', '=', self.user_a.id)], limit=1)
        new_user = self._make_portal_user('Portal C', 'pc@example.com')
        cuser.write({'user': new_user.id})
        self.assertFalse(self.user_a.has_group(
            'connect_portal.group_connect_portal_agent'))
        self.assertTrue(new_user.has_group(
            'connect_portal.group_connect_portal_agent'))

    def test_manage_group_branch_portal(self):
        """A share user linked to connect.user lands in the portal group,
        never in group_connect_user."""
        self.assertTrue(self.user_a.has_group(
            'connect_portal.group_connect_portal_agent'))
        self.assertFalse(self.user_a.has_group('connect.group_user'))

    def test_manage_group_branch_internal_unchanged(self):
        """manage_group on an internal-user connect.user falls through to core
        (group_connect_user), never the portal group."""
        internal = self.env['res.users'].create({
            'name': 'Internal Agent',
            'login': 'internal_agent@example.com',
        })
        self.assertFalse(internal.share)
        cuser = self.env['connect.user'].with_context(no_twilio_create=True).create({
            'username': 'internalagent',
            'domain': self.domain.id,
            'user': internal.id,
        })
        # Core's auto-call is dead, so exercise the branch explicitly.
        cuser.manage_group('add')
        self.assertTrue(internal.has_group('connect.group_user'))
        self.assertFalse(internal.has_group(
            'connect_portal.group_connect_portal_agent'))

    # ------------------------------------------------------------------
    # Access gate
    # ------------------------------------------------------------------
    def test_access_gate(self):
        self.assertTrue(self.user_a._can_access_connect_portal())
        # Portal user with neither group nor agent.
        plain = self._make_portal_user('Plain Portal', 'plain@example.com')
        self.assertFalse(plain._can_access_connect_portal())
        # Internal admin is not a portal agent.
        self.assertFalse(
            self.env.ref('base.user_admin')._can_access_connect_portal())

    # ------------------------------------------------------------------
    # Token widening
    # ------------------------------------------------------------------
    def test_token_gate_widened(self):
        ConnectUser = self.env['connect.user']
        self.assertTrue(
            ConnectUser.with_user(self.user_a)._can_issue_client_token())
        plain = self._make_portal_user('Plain Portal 2', 'plain2@example.com')
        grouped = self._make_portal_user('Group Only', 'grouponly@example.com')
        grouped.group_ids += self.portal_group
        self.agent_b.connect_user_id.active = False
        for user in (plain, grouped, self.user_b, self.env.ref('base.public_user')):
            with self.subTest(login=user.login):
                self.assertFalse(ConnectUser.with_user(user)._can_issue_client_token())

    def test_only_a_portal_agent_in_use_is_given_a_twilio_token(self):
        settings = self.env['connect.settings'].sudo()
        for name, value in (('account_sid', 'AC' + '0' * 32), ('twilio_api_key', 'SK' + '0' * 32),
                            ('twilio_api_secret', 'secret')):
            settings.set_param(name, value)
        self.startPatcher(patch.object(
            type(self.env['connect.user']), '_get_phone_provider', return_value='twilio'))
        self.agent_b.connect_user_id.active = False
        plain = self._make_portal_user('Plain Portal 3', 'plain3@example.com')

        def token(user):
            return self.env['connect.user'].with_user(user).sudo().get_client_token()['token']

        self.assertTrue(token(self.user_a))
        for user in (plain, self.user_b, self.env.ref('base.public_user')):
            with self.subTest(login=user.login):
                self.assertFalse(token(user))

    def test_a_portal_agent_is_told_only_their_own_and_the_default_caller_id(self):
        settings = self.env['connect.settings'].sudo()
        for name, value in (('account_sid', 'AC' + '0' * 32), ('twilio_api_key', 'SK' + '0' * 32),
                            ('twilio_api_secret', 'secret')):
            settings.set_param(name, value)
        self.startPatcher(patch.object(
            type(self.env['connect.user']), '_get_phone_provider', return_value='twilio'))
        callers = self.env['connect.twilio.outgoing_callerid'].with_context(no_twilio_create=True)
        callers.search([]).is_default = False
        shared, own, other = callers.create([
            {'friendly_name': name, 'number': number, 'callerid_type': 'number', 'is_default': default}
            for name, number, default in (
                ('Shared', '+15550100001', True),
                ('Own', '+15550100002', False),
                ('Other', '+15550100003', False))])
        self.agent_a.connect_user_id.twilio_outgoing_callerid = own
        self.agent_b.connect_user_id.twilio_outgoing_callerid = other

        data = self.env['connect.user'].with_user(self.user_a).sudo().get_client_token()

        self.assertEqual(data['caller_ids'], [own.number, shared.number])
        self.assertEqual(data['outgoing_callerid'], own.number)
        self.assertIsInstance(data['voice_messages'], bool)
        self.assertIsInstance(data['browser_whatsapp'], bool)

    # ------------------------------------------------------------------
    # Record-rule isolation
    # ------------------------------------------------------------------
    def test_agent_isolation(self):
        """Portal agent A sees only their own agent row; B's is unreadable."""
        visible = self.env['connect.agent'].with_user(self.user_a).search([])
        self.assertIn(self.agent_a, visible)
        self.assertNotIn(self.agent_b, visible)
        with self.assertRaises(AccessError):
            self.agent_b.with_user(self.user_a).read(['display_name'])

    def test_voicemail_box_isolation(self):
        """Portal agent A sees only the box they are a member of."""
        visible = self.env['connect.voicemail_box'].with_user(
            self.user_a).search([])
        self.assertIn(self.box_a, visible)
        self.assertNotIn(self.box_b, visible)
        with self.assertRaises(AccessError):
            self.box_b.with_user(self.user_a).read(['name'])
