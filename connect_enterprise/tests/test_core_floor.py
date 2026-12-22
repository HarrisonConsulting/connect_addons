# -*- coding: utf-8 -*-
"""The seams in core that the modules in this repository are built on."""

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestCoreFloor(TransactionCase):

    def _assert_method(self, model, name):
        self.assertTrue(
            callable(getattr(self.env[model], name, None)),
            'Core is too old for this repository: %s.%s is missing.' % (model, name))

    def test_phone_lines(self):
        self._assert_method('connect.user', 'get_phone_lines')

    def test_softphone_capabilities(self):
        self._assert_method('connect.channel', 'softphone_capabilities')

    def test_hangup_softphone_call(self):
        self._assert_method('connect.channel', 'hangup_softphone_call')
