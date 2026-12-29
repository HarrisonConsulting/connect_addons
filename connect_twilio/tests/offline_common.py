"""The call lifecycle tests with a made-up call in place of the carrier's."""
from types import SimpleNamespace
from uuid import uuid4

from odoo.tests import TransactionCase


class OfflineCallCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.twilio_test_sid = 'AC' + uuid4().hex
        cls.twilio_test_token = uuid4().hex
        settings = cls.env['connect.settings'].sudo()
        for key, value in (('twilio_auto_sync', False), ('account_sid', cls.twilio_test_sid),
                           ('auth_token', cls.twilio_test_token), ('twilio_verify_requests', True)):
            settings.set_param(key, value)

    def _make_test_call(self, **_kwargs):
        return SimpleNamespace(sid='CA' + uuid4().hex, status='queued')
