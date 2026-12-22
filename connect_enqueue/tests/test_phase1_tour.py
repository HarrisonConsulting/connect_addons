# -*- coding: utf-8 -*-
"""JS tour driver — runs the ActivityToggle tours under HttpCase.

The widget renders inside the softphone Phone component, and connect only
registers that component when get_client_token() mints a credential — so a
database without WebRTC settings mounts no phone, renders no widget, and every
tour here times out on step one having proved nothing. Seeding a throwaway
credential is what makes these tours real, and the loopback transport in
connect's test bundle is what keeps a fake credential from costing anything: it
registers without a network, so nothing is ever rejected.

These tests also pre-seed a connect.agent so the widget's state-loading RPC
returns success.
"""

from odoo.tests import HttpCase, tagged


@tagged('post_install', '-at_install')
class TestPhase1Tour(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Domain + connect.user pinned to the admin Odoo user so the
        # widget's _resolve_agent finds an agent for the admin user.
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Tour Domain',
            'subdomain': 'tour',
        })
        # connect.user is UNIQUE on "user"; a production-faithful database
        # already carries the admin's own connect.user, so adopt it rather
        # than minting a second one.
        admin = cls.env.ref('base.user_admin')
        cls.connect_user = cls.env['connect.user'].search(
            [('user', '=', admin.id)], limit=1)
        if cls.connect_user:
            cls.connect_user.write({
                'domain': cls.domain.id,
                'sip_enabled': False,
                'client_enabled': True,
            })
        else:
            cls.connect_user = cls.env['connect.user'].create({
                'username': 'touradmin',
                'domain': cls.domain.id,
                'sip_enabled': False,
                'client_enabled': True,
                'user': admin.id,
            })
        cls.agent = cls.env['connect.agent'].search(
            [('connect_user_id', '=', cls.connect_user.id)], limit=1)
        if not cls.agent:
            cls.agent = cls.env['connect.agent'].create({
                'connect_user_id': cls.connect_user.id,
            })
        cls._enable_softphone()

    @classmethod
    def _enable_softphone(cls):
        """Make get_client_token() mint a credential so the phone mounts.

        The values only have to be well-formed; nothing ever presents them to
        a provider.
        """
        Settings = cls.env['connect.settings'].sudo()
        Settings.set_param('webrtc_provider', 'twilio')
        Settings.set_param('account_sid', 'AC' + '0' * 32)
        Settings.set_param('twilio_api_key', 'SK' + '0' * 32)
        Settings.set_param('twilio_api_secret', 's' * 32)

    def test_activity_change_tour(self):
        # Move agent to Ready first so Lunch is a real transition.
        self.agent.set_activity(
            self.env.ref('connect_enqueue.activity_ready').id)
        self.start_tour('/odoo', 'agent_activity_change_tour',
                        login=self.env.ref('base.user_admin').login)

    def test_reason_picker_tour(self):
        self.agent.set_activity(
            self.env.ref('connect_enqueue.activity_ready').id)
        self.start_tour('/odoo', 'agent_reason_picker_tour',
                        login=self.env.ref('base.user_admin').login)

    def test_acw_extend_tour(self):
        # Pre-seed agent into ACW with a disposition so the tour starts
        # in the right state.
        self.agent.set_activity(
            self.env.ref('connect_enqueue.activity_acw').id,
            reason=self.env.ref('connect_enqueue.reason_acw_resolved'),
        )
        self.start_tour('/odoo', 'agent_acw_extend_tour',
                        login=self.env.ref('base.user_admin').login)
