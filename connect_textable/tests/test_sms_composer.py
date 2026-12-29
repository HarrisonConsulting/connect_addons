# -*- coding: utf-8 -*-
"""Textable contributes From lines only while it is the provider that sends."""
from unittest.mock import patch
from uuid import uuid4

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, new_test_user, tagged

from .common import TextableFixtureMixin


def _parent_method_class(model, method):
    """The next class in the MRO that defines ``method`` after Textable."""
    seen = False
    for cls in type(model).__mro__:
        if getattr(cls, '_module', None) == 'connect_textable' and method in cls.__dict__:
            seen = True
            continue
        if seen and method in cls.__dict__:
            return cls
    raise AssertionError('no parent implementation of %s' % method)


@tagged('post_install', '-at_install')
class TestTextableSmsFrom(TextableFixtureMixin, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.run_tag = uuid4().hex[:8]
        cls.sender_user = new_test_user(
            cls.env, login='textable-from-%s' % cls.run_tag,
            groups='base.group_user,connect.group_user')
        cls.connect_user = cls._connect_user(cls.sender_user)
        cls.other_odoo = new_test_user(
            cls.env, login='textable-other-%s' % cls.run_tag,
            groups='base.group_user,connect.group_user')
        cls.other_connect = cls._connect_user(cls.other_odoo)
        tag = cls.run_tag
        cls.archived = cls._number(
            'Archived', '+13125550131', 'tx-arch-%s' % tag, False, False,
            sequence=1, active=False)
        cls.unapproved = cls._number(
            'Unapproved', '+13125550132', 'tx-wait-%s' % tag, False, False,
            approved=False, sequence=2)
        cls.someone_else = cls._number(
            'Someone else', '+13125550133', 'tx-else-%s' % tag, False, False,
            assigned=False, sequence=3, user_ids=[(4, cls.other_connect.id)])
        cls.primary = cls._number(
            'Primary', '+13125550134', 'tx-prim-%s' % tag, False, False,
            sequence=4)
        cls.later = cls._number(
            'Later', '+13125550135', 'tx-late-%s' % tag, False, False,
            sequence=5)

    def _composer(self):
        return self.env['sms.composer'].with_user(self.sender_user)

    def test_sendable_lines_are_listed_only_while_textable_sends(self):
        Settings = type(self.env['connect.settings'])
        composer = self._composer()
        with patch.object(Settings, '_get_message_provider', return_value='textable'):
            listed = dict(composer._list_all_numbers())
        self.assertEqual(listed.get(self.primary.phone_number), self.primary.phone_number)
        self.assertEqual(listed.get(self.later.phone_number), self.later.phone_number)
        self.assertNotIn(self.archived.phone_number, listed)
        self.assertNotIn(self.unapproved.phone_number, listed)
        self.assertNotIn(self.someone_else.phone_number, listed)
        with patch.object(Settings, '_get_message_provider', return_value='twilio'):
            listed = dict(composer._list_all_numbers())
        self.assertNotIn(self.primary.phone_number, listed)
        self.assertNotIn(self.later.phone_number, listed)

    def test_default_from_is_the_first_assigned_sendable_number(self):
        Settings = type(self.env['connect.settings'])
        composer = self._composer()
        with patch.object(Settings, '_get_message_provider', return_value='textable'):
            self.assertEqual(
                composer._default_outgoing_callerid(), self.primary.phone_number)
        with patch.object(Settings, '_get_message_provider', return_value='twilio'):
            self.assertNotEqual(
                composer._default_outgoing_callerid(), self.primary.phone_number)

    def test_both_methods_call_super_first(self):
        Settings = type(self.env['connect.settings'])
        composer = self._composer()
        Number = type(self.env['connect.textable.number'])
        real_search = Number.search
        calls = []

        def search(self, domain, *args, **kwargs):
            calls.append('search')
            return real_search(self, domain, *args, **kwargs)

        def super_list(self):
            calls.append('super')
            return [('+19995550001', '+19995550001')]

        def super_default(self):
            calls.append('super')
            return '+19995550001'

        list_parent = _parent_method_class(composer, '_list_all_numbers')
        default_parent = _parent_method_class(composer, '_default_outgoing_callerid')
        with patch.object(list_parent, '_list_all_numbers', super_list), \
                patch.object(Settings, '_get_message_provider', return_value='textable'), \
                patch.object(Number, 'search', search):
            listed = composer._list_all_numbers()
        self.assertEqual(calls, ['super', 'search'])
        self.assertEqual(listed[0], ('+19995550001', '+19995550001'))
        self.assertIn(self.primary.phone_number, dict(listed))

        calls.clear()
        with patch.object(list_parent, '_list_all_numbers', super_list), \
                patch.object(Settings, '_get_message_provider', return_value='twilio'), \
                patch.object(Number, 'search', search):
            listed = composer._list_all_numbers()
        self.assertEqual(calls, ['super'])
        self.assertNotIn(self.primary.phone_number, dict(listed))

        calls.clear()
        with patch.object(default_parent, '_default_outgoing_callerid', super_default), \
                patch.object(Settings, '_get_message_provider', return_value='textable'), \
                patch.object(Number, 'search', search):
            chosen = composer._default_outgoing_callerid()
        self.assertEqual(calls[0], 'super')
        self.assertLess(calls.index('super'), calls.index('search'))
        self.assertEqual(chosen, self.primary.phone_number)

        calls.clear()

        def search_empty(self, domain, *args, **kwargs):
            calls.append('search')
            return self.browse()

        with patch.object(default_parent, '_default_outgoing_callerid', super_default), \
                patch.object(Settings, '_get_message_provider', return_value='textable'), \
                patch.object(Number, 'search', search_empty):
            chosen = composer._default_outgoing_callerid()
        self.assertEqual(calls, ['super', 'search'])
        self.assertEqual(chosen, '+19995550001')

        calls.clear()
        with patch.object(default_parent, '_default_outgoing_callerid', super_default), \
                patch.object(Settings, '_get_message_provider', return_value='twilio'), \
                patch.object(Number, 'search', search):
            chosen = composer._default_outgoing_callerid()
        self.assertEqual(calls, ['super'])
        self.assertNotEqual(chosen, self.primary.phone_number)

    def test_the_composer_opens_without_a_chosen_provider_and_refuses_to_send(self):
        with patch.object(type(self.env['connect.settings']), '_get_message_provider',
                          side_effect=UserError('Choose a provider.')):
            wizard = self.env['sms.composer'].create({
                'composition_mode': 'numbers', 'numbers': '+12025550123', 'body': 'Test'})
            self.assertFalse(wizard.outgoing_callerid)
            with self.assertRaisesRegex(UserError, 'Choose a provider'):
                wizard.action_send_sms()
