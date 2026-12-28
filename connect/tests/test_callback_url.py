"""The address a phone service calls back on: the shared one, unless a provider has one of its own."""
from odoo.tests import TransactionCase, tagged

from ..tools.callback_url import CALLBACK_URL, callback_origin

SHARED = 'https://odoo.example.invalid'
BASE = 'https://base.example.invalid'
OWN = 'https://voice.example.invalid'


@tagged('post_install', '-at_install')
class TestCallbackUrl(TransactionCase):
    def setUp(self):
        super().setUp()
        self.parameters = self.env['ir.config_parameter'].sudo()
        self.parameters.set_param('web.base.url', BASE)
        self.set_shared(SHARED)
        self.set_own('apidaze', False)

    def set_shared(self, value):
        self.parameters.set_param('connect.api_url', value)

    def set_own(self, provider, value):
        self.parameters.set_param(CALLBACK_URL % provider, value)

    def url(self, provider='apidaze'):
        return self.env['connect.settings']._callback_url(provider)

    def test_without_an_address_of_its_own_a_provider_uses_the_shared_one(self):
        """The shared address comes first, then the address of the database."""
        self.assertEqual(self.url(), SHARED)
        self.set_shared(False)
        self.assertEqual(self.url(), BASE)

    def test_an_address_of_its_own_moves_one_provider_alone(self):
        """Another provider and the shared address stay where they are."""
        self.set_own('apidaze', OWN + '/')
        self.assertEqual(self.url(), OWN)
        self.assertEqual(self.url('twilio'), SHARED)
        self.assertEqual(self.parameters.get_param('connect.api_url'), SHARED)

    def test_an_address_that_is_not_a_plain_https_address_answers_nothing(self):
        """A mistake moves no calls to the shared address."""
        for value in ('http://voice.example.invalid', OWN + '/path', 'https://user:secret@voice.example.invalid',
                      OWN + '?x=1', OWN + '#part', 'https://localhost', OWN + ':99999', OWN + ':port',
                      'voice.example.invalid'):
            with self.subTest(value=value):
                self.set_own('apidaze', value)
                self.assertEqual(self.url(), '')

    def test_the_shared_address_keeps_its_path_and_loses_its_closing_slash(self):
        """The shared address answers as it always has: https only."""
        self.set_shared('http://odoo.example.invalid')
        self.assertEqual(self.url(), '')
        self.set_shared(SHARED + '/odoo/')
        self.assertEqual(self.url(), SHARED + '/odoo')

    def test_a_port_is_kept(self):
        """The host and port are the whole address."""
        self.assertEqual(callback_origin(' https://voice.example.invalid:8443/ '), OWN + ':8443')
