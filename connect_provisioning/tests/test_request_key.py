import re

from odoo.tests import tagged

from odoo.addons.connect_provisioning.tools import request_key as keys

from .common import ProvisioningCase


@tagged('post_install', '-at_install')
class TestRequestKey(ProvisioningCase):

    def test_key_is_stable_and_ignores_key_order(self):
        """The same call always has the same key, however the payload is ordered."""
        a = keys.request_key('db', 1, 'voicetel', 'order', {'numbers': ['+13125550199'], 'route': 'voiceml'}, 1)
        b = keys.request_key('db', 1, 'voicetel', 'order', {'route': 'voiceml', 'numbers': ['+13125550199']}, 1)
        self.assertEqual(a, b)
        self.assertRegex(a, r'^[0-9a-f]{64}$')

    def test_attempt_changes_the_key_but_not_the_fingerprint(self):
        """A retry the carrier states changed nothing is a new call with the same open-duplicate fingerprint."""
        payload = {'numbers': ['+13125550199']}
        self.assertNotEqual(
            keys.request_key('db', 1, 'voicetel', 'order', payload, 1),
            keys.request_key('db', 1, 'voicetel', 'order', payload, 2))
        self.assertEqual(
            keys.payload_fingerprint('db', 1, 'voicetel', 'order', payload),
            keys.payload_fingerprint('db', 1, 'voicetel', 'order', payload))

    def test_every_input_changes_the_key(self):
        base = ('db', 1, 'voicetel', 'order', {'numbers': ['+13125550199']}, 1)
        reference = keys.request_key(*base)
        variants = [
            ('other', 1, 'voicetel', 'order', {'numbers': ['+13125550199']}, 1),
            ('db', 2, 'voicetel', 'order', {'numbers': ['+13125550199']}, 1),
            ('db', 1, 'apidaze', 'order', {'numbers': ['+13125550199']}, 1),
            ('db', 1, 'voicetel', 'release', {'numbers': ['+13125550199']}, 1),
            ('db', 1, 'voicetel', 'order', {'numbers': ['+13125550100']}, 1),
        ]
        for variant in variants:
            self.assertNotEqual(reference, keys.request_key(*variant), variant)

    def test_confirm_stores_a_key_that_matches_the_function(self):
        with self.adapters(voicetel=self.fake_adapter()):
            request = self.make_order()
            self.confirm(request)
        database = request._database_uuid()
        self.assertEqual(request.request_key, keys.request_key(
            database, self.company.id, 'voicetel', 'order', request.payload_resolved, request.attempt))
        self.assertTrue(re.match(r'^[0-9a-f]{64}$', request.payload_fingerprint))

    def fake_adapter(self):
        from .common import FakeAdapter
        return FakeAdapter()
