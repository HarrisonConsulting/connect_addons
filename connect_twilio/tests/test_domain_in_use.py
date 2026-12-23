"""A SIP domain people still use is refused before the carrier is asked."""
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged

from .common import TwilioTestCommon


@tagged('post_install', '-at_install')
class TestDomainInUse(TwilioTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with patch.object(type(cls.env['connect.settings']), 'get_client', return_value=None):
            cls.domain = cls.env['connect.twilio.domain'].with_context(no_twilio_create=True).create({
                'friendly_name': 'In use', 'subdomain': 'inusecheck'})
        cls.person = cls._create_connect_user('domain_holder', username='domainholder',
                                              domain=cls.domain.id)

    def test_domain_with_people_is_refused_before_the_carrier(self):
        with patch.object(type(self.env['connect.settings']), 'get_client') as client, \
                self.assertRaisesRegex(ValidationError, 'still use this SIP domain'):
            self.domain.unlink()
        client.assert_not_called()
        self.assertTrue(self.domain.exists())
        self.assertTrue(self.person.exists())

    def test_empty_domain_passes_the_check(self):
        with patch.object(type(self.env['connect.settings']), 'get_client', return_value=None):
            empty = self.env['connect.twilio.domain'].with_context(no_twilio_create=True).create({
                'friendly_name': 'Empty', 'subdomain': 'emptycheck'})
        empty._check_no_people()
