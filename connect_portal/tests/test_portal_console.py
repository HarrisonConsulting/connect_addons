# -*- coding: utf-8 -*-
"""connect_portal agent-console tests.

The console reuses the existing queue engine agent/work controllers and the
bus channel; the portal only adds the gated page + frontend shell. These tests
assert the page renders for an agent and that the reused agent controller is
reachable by a portal agent (the reuse claim — no new data endpoints).
"""

import json

from odoo import Command
from odoo.tests import HttpCase, tagged


@tagged('post_install', '-at_install')
class TestPortalConsole(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({'friendly_name': 'Console Domain', 'subdomain': 'consdom'})
        cls.user = cls.env['res.users'].create({
            'name': 'Console Agent',
            'login': 'consagent@example.com',
            'password': 'consagent@example.com',
            'group_ids': [Command.link(cls.env.ref('base.group_portal').id)],
        })
        cuser = cls.env['connect.user'].with_context(no_twilio_create=True).create({
            'username': 'consagent',
            'domain': cls.domain.id,
            'user': cls.user.id,
        })
        cls.env['connect.agent'].create(
            {'connect_user_id': cuser.id, 'is_portal': True})

    def test_console_page_renders_for_agent(self):
        self.authenticate('consagent@example.com', 'consagent@example.com')
        resp = self.url_open('/connect-portal/console')
        self.assertEqual(resp.status_code, 200)

    def test_reused_agent_controller_reachable(self):
        """A portal agent reaches the existing /connect/queue/agent/state
        controller unchanged — the reuse the console depends on."""
        self.authenticate('consagent@example.com', 'consagent@example.com')
        resp = self.url_open(
            '/connect/queue/agent/state',
            data=json.dumps({'jsonrpc': '2.0', 'method': 'call', 'params': {}}),
            headers={'Content-Type': 'application/json'})
        self.assertEqual(resp.status_code, 200)
        result = resp.json().get('result') or {}
        self.assertTrue(result.get('success'))
        self.assertTrue(result.get('agent_id'))

    def test_softphone_token_route_gated(self):
        """The softphone fetches its token from a portal_route_guard-gated
        route (not raw call_kw), so connect.user needs no portal ACL, and the
        scripts to load come with it from the agent's provider."""
        self.authenticate('consagent@example.com', 'consagent@example.com')
        resp = self.url_open(
            '/connect-portal/softphone/token',
            data=json.dumps({'jsonrpc': '2.0', 'method': 'call', 'params': {}}),
            headers={'Content-Type': 'application/json'})
        self.assertEqual(resp.status_code, 200)
        result = resp.json().get('result')
        self.assertIsInstance(result, dict)
        self.assertEqual(
            result.get('scripts'),
            self.env['connect.user'].with_user(self.user).sudo()._softphone_scripts())
