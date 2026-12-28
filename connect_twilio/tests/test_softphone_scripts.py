# -*- coding: utf-8 -*-
"""A softphone outside the backend phone loads the Twilio SDK only for a
Twilio line."""

from odoo import api
from odoo.tests import TransactionCase, tagged
from odoo.tools.misc import file_path

from odoo.addons.connect_twilio.models.user import TWILIO_SDK_URL


@tagged('post_install', '-at_install')
class TestSoftphoneScripts(TransactionCase):

    def _scripts_for(self, provider):
        @api.model
        def _get_phone_provider(model):
            return provider

        self.patch(type(self.env['connect.user']), '_get_phone_provider', _get_phone_provider)
        return self.env['connect.user']._softphone_scripts()

    def test_a_twilio_line_loads_the_vendored_sdk(self):
        self.assertEqual(self._scripts_for('twilio'), [TWILIO_SDK_URL])
        self.assertTrue(file_path(TWILIO_SDK_URL.lstrip('/')))

    def test_another_line_loads_nothing_of_twilio(self):
        for provider in ('voicetel', False):
            with self.subTest(provider=provider):
                self.assertNotIn(TWILIO_SDK_URL, self._scripts_for(provider))
