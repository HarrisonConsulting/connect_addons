"""Whether Twilio's web phone is on by default follows the carriers installed."""
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestOnlyProvider(TransactionCase):

    def _with_providers(self, keys):
        field = self.env['connect.user']._fields['originate_provider']
        return patch.object(type(field), 'get_values', return_value=keys)

    def test_twilio_alone_is_the_only_provider(self):
        with self._with_providers(['twilio']):
            self.assertTrue(self.env['connect.user']._twilio_is_only_provider())

    def test_a_second_carrier_turns_the_default_off(self):
        for other in ('freeswitch', 'a_carrier_added_later'):
            with self.subTest(other=other), self._with_providers(['twilio', other]):
                self.assertFalse(self.env['connect.user']._twilio_is_only_provider())

    def test_an_apidaze_line_leaves_the_twilio_phone_on(self):
        with self._with_providers(['twilio', 'apidaze']):
            self.assertTrue(self.env['connect.user']._twilio_is_only_provider())
