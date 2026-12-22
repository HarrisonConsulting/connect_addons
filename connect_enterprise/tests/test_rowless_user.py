# -*- coding: utf-8 -*-
"""A person with no tool rows, on a database with several providers.

Freezes what connect/models/user.py does today in _get_phone_provider: nothing
chosen means offline, not a guess.
"""

from uuid import uuid4

from odoo.tests import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestRowlessUser(TransactionCase):

    def setUp(self):
        super().setUp()
        self.options = self.env['connect.user']._fields['originate_provider'].get_values(self.env)
        if len(self.options) < 2:
            self.skipTest('Needs two providers installed, found %s.' % self.options)
        self.odoo_user = new_test_user(self.env, login='rowless-%s' % uuid4().hex)
        self.as_user = self.env['connect.user'].with_user(self.odoo_user)

    def _connect_user(self, **values):
        return self.env['connect.user'].with_context(
            no_clear_cache=True, no_twilio_create=True,
        ).create({'user': self.odoo_user.id, **values})

    def test_no_connect_user_is_offline(self):
        self.assertFalse(self.as_user._get_phone_provider())
        self.assertEqual(self.as_user.get_phone_lines('nonce')['lines'], [])

    def test_rowless_and_unselected_is_offline(self):
        connect_user = self._connect_user()
        self.assertFalse(connect_user.tool_assignment_ids)
        self.assertFalse(connect_user.originate_provider)
        self.assertFalse(self.as_user._get_phone_provider())
        self.assertEqual(self.as_user.get_phone_lines('nonce')['lines'], [])

    def test_rowless_with_a_stored_provider_keeps_it(self):
        for key in self.options:
            with self.subTest(key=key):
                connect_user = self.env['connect.user'].search(
                    [('user', '=', self.odoo_user.id)]) or self._connect_user()
                connect_user.originate_provider = key
                self.assertFalse(connect_user.tool_assignment_ids)
                self.assertEqual(connect_user.originate_provider, key)
                self.assertEqual(self.as_user._get_phone_provider(), key)

    def test_twilio_row_owner_stays_twilio(self):
        self.assertIn('twilio', self.options)
        connect_user = self._connect_user()
        tool = self.env['connect.tool'].create({'name': 'Desk', 'adapter': 'twilio'})
        self.env['connect.user.tool'].create({
            'user_id': connect_user.id, 'tool_id': tool.id, 'role': 'active', 'use': 'voice',
        })
        self.assertEqual(connect_user.originate_provider, 'twilio')
        self.assertEqual(self.as_user._get_phone_provider(), 'twilio')
