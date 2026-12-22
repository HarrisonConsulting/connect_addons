# -*- coding: utf-8 -*-
"""The caller card and the waiting chip on the phone, with one line and with two.

The mint is patched and the transports are the test bundle's loopback, so no call
leaves the browser.
"""

from odoo import api
from odoo.addons.connect.tests.test_phone_lines import patch_line_options
from odoo.tests import HttpCase, tagged

CALLER = '+14155550199'
WAITING_CALLER = '+14155550198'


@tagged('post_install', '-at_install')
class TestPhoneComposition(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.admin = cls.env.ref('base.user_admin')
        # A cold load_menus holds the one test cursor past the lock timeout
        # while the browser fetches assets, so warm it outside the browser.
        cls.env['ir.ui.menu'].with_user(cls.admin).load_web_menus('')

    def setUp(self):
        super().setUp()
        patch_line_options(self)
        ConnectUser = self.env['connect.user'].with_context(
            no_clear_cache=True, no_twilio_create=True)
        self.connect_user = ConnectUser.search([('user', '=', self.admin.id)], limit=1)
        self.connect_user = self.connect_user or ConnectUser.create({'user': self.admin.id})
        self.env['connect.user.tool'].search([('user_id', '=', self.connect_user.id)]).unlink()
        for number in (CALLER, WAITING_CALLER):
            self._spam_caller(number)
        self.mints = []
        mints = self.mints

        @api.model
        def get_client_token(model, nonce=False):
            mints.append(model.env.context.get('connect_tool_id'))
            return {'token': 'phone-composition-token'}

        self.patch(type(self.env['connect.user']), 'get_client_token', get_client_token)

    def _spam_caller(self, number):
        reputation = self.env['connect.caller.reputation'].create({'e164': number})
        self.env['connect.caller.mark'].create({
            'reputation_id': reputation.id,
            'source_id': self.env.ref('connect_caller_intel.source_staff').id,
            'reporter': 'Staff',
            'category': 'spam',
            'external_ref': 'staff:phone_composition:%s' % number,
        })
        call = self.env['connect.call'].create({
            'direction': 'incoming',
            'status': 'ringing',
            'caller': number,
            'called': '+15559990002',
            'caller_reputation_id': reputation.id,
            'caller_verdict': 'likely_spam',
        })
        self.env['connect.caller.signal'].create({
            'call_id': call.id,
            'reputation_id': reputation.id,
            'code': 'staff_marked',
            'severity': 'high',
            'reason': 'Marked as spam by staff',
        })

    def _line(self, name, adapter, sequence):
        tool = self.env['connect.tool'].create({'name': name, 'adapter': adapter})
        self.env['connect.user.tool'].create({
            'user_id': self.connect_user.id,
            'tool_id': tool.id,
            'role': 'active',
            'use': 'voice',
            'sequence': sequence,
        })
        return tool

    def test_one_line(self):
        self._line('Desk', 'twilio', 10)
        self.start_tour('/odoo', 'connect_caller_intel_one_line_tour', login=self.admin.login)
        self.assertEqual(self.mints, [None], 'One line mints once, with no context.')

    def test_two_lines(self):
        desk = self._line('Desk', 'twilio', 10)
        sales = self._line('Sales plan', 'other_voice', 20)
        self.start_tour('/odoo', 'connect_caller_intel_two_lines_tour', login=self.admin.login)
        self.assertEqual(sorted(self.mints), sorted([desk.id, sales.id]))
