# -*- coding: utf-8 -*-
"""VoiceTel carries no park action, so its lines offer no Park."""

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestParkUnavailable(TransactionCase):

    def test_a_voicetel_line_offers_no_park(self):
        self.assertFalse(self.env['connect.channel'].softphone_capabilities('voicetel')['park'])
        caps = self.env['connect.carrier'].carrier_capabilities('voicetel')
        self.assertFalse(caps['park_call'])
        self.assertFalse(caps['retrieve_call'])
