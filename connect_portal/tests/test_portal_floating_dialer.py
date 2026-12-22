# -*- coding: utf-8 -*-
"""connect_portal floating-dialer tests.

The widget is injected into portal.frontend_layout's #wrapwrap, gated by
``_can_access_connect_portal()`` and suppressed on the /connect-portal/* pages
(the console is the call host there). These tests assert the gating in the
server-rendered HTML and run a browser tour proving the widget mounts and the
CtiBus runs in mirror mode (no Twilio needed - a mirror never registers a
Device).
"""

from odoo import Command
from odoo.tests import HttpCase, tagged

MOUNT_MARKER = 'connect_portal.floating_dialer'


@tagged('post_install', '-at_install')
class TestPortalFloatingDialer(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({'friendly_name': 'Float Domain', 'subdomain': 'floatdom'})
        cls.agent_user = cls.env['res.users'].create({
            'name': 'Float Agent',
            'login': 'floatagent@example.com',
            'password': 'floatagent@example.com',
            'group_ids': [Command.link(cls.env.ref('base.group_portal').id)],
        })
        cuser = cls.env['connect.user'].with_context(no_twilio_create=True).create({
            'username': 'floatagent',
            'domain': cls.domain.id,
            'user': cls.agent_user.id,
        })
        cls.env['connect.agent'].create(
            {'connect_user_id': cuser.id, 'is_portal': True})

        # A plain portal user with no connect.agent — must NOT get the widget.
        cls.plain_user = cls.env['res.users'].create({
            'name': 'Plain Portal',
            'login': 'plainportal@example.com',
            'password': 'plainportal@example.com',
            'group_ids': [Command.link(cls.env.ref('base.group_portal').id)],
        })

    def test_widget_mounts_on_frontend_for_agent(self):
        self.authenticate('floatagent@example.com', 'floatagent@example.com')
        resp = self.url_open('/my')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(MOUNT_MARKER, resp.text,
                      "agent should get the floating dialer on a frontend page")

    def test_widget_suppressed_on_console_page(self):
        """The console IS the host; a mirror beside it would be redundant."""
        self.authenticate('floatagent@example.com', 'floatagent@example.com')
        resp = self.url_open('/connect-portal/console')
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(MOUNT_MARKER, resp.text,
                         "the widget must be suppressed on /connect-portal/*")

    def test_widget_absent_for_non_agent(self):
        self.authenticate('plainportal@example.com', 'plainportal@example.com')
        resp = self.url_open('/my')
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(MOUNT_MARKER, resp.text,
                         "a non-agent portal user must not get the widget")

    def test_floating_dialer_tour(self):
        self.start_tour('/my', 'connect_portal_floating_dialer',
                        login='floatagent@example.com')
