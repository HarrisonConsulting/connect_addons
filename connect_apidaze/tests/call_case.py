"""One person on one line, a fake carrier, and what the browser was told."""
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, new_test_user

from ..tools import words
from .fake_carrier import FakeCarrier
from .fixtures import BEARER, DESTINATION, build_line, live_carrier


class CallCase(TransactionCase):
    # A test of the account check itself sets this to False and so runs the real check.
    stand_in_for_the_account = True

    def setUp(self):
        super().setUp()
        live_carrier(self, account=self.stand_in_for_the_account)
        self.user = new_test_user(self.env, login='call_case_agent',
                                  groups='base.group_user,connect.group_user')
        self.config, self.endpoint = build_line(self.env, self.user)
        # Calling is turned on here whatever the fake carrier would answer: a test of the check itself starts from on.
        with patch.object(type(self.config), '_check_account', lambda config: ('ok', words.ACCOUNT_WORDS['ok'])):
            self.config._turn_on_dialing()
        self.intents = self.env['connect.apidaze.intent']
        self.settings = self.env['connect.settings'].with_user(self.user)
        self.key = 'k' * 43
        self.told = []

        def sendone(model, target, kind, message):
            if kind == 'connect_call_state':
                self.told.append(dict(message, target=target))
        for active in (
                patch.object(type(self.intents), '_transaction', lambda model, fn: fn(model.env)),
                patch.object(type(self.env['bus.bus']), '_sendone', sendone)):
            active.start()
            self.addCleanup(active.stop)

    def carrier(self, mode='default', **kwargs):
        carrier = FakeCarrier(mode, **kwargs).start()
        self.addCleanup(carrier.stop)
        return carrier

    def place(self):
        return self.settings.originate_call(DESTINATION, idempotency_key=self.key)

    def intent(self):
        return self.intents.search([('key', '=', self.key)])

    def fetch(self, params):
        """One script fetch, answered as the controller answers it."""
        return self.intents._callback(self.config.id, BEARER, params)

    def dial(self, params):
        """A first fetch: the script the call dials with. The SIP phone answering is all the carrier needs."""
        script = self.fetch(params)
        self.assertNotIn('<bind', script)
        return script

    def dialing(self, mode='default', **kwargs):
        """A call placed and answered on the SIP phone, which the first fetch told to dial the number."""
        carrier = self.carrier(mode, **kwargs)
        self.place()
        first = carrier.fetches()[0]
        script = self.fetch(first)
        self.assertIn('<dial ', script)
        self.assertIn('<number>', script)
        self.assertNotIn('<bind', script)
        self.assertEqual(self.intent().state, 'dialing')
        return carrier

    def words(self):
        return [(message['state'], message['reason_code']) for message in self.told]

    def ago(self, seconds):
        return fields.Datetime.now() - timedelta(seconds=seconds)

    def during_get(self, carrier, work):
        """Run WORK the first time the carrier is asked about a call, then answer."""
        get, done = carrier._get, []

        def slow(sid):
            if not done:
                done.append(True)
                work()
            return get(sid)
        carrier._get = slow
