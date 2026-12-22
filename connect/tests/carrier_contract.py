# -*- coding: utf-8 -*-
"""What every carrier owes the queue and campaign engines.

A carrier's own tests subclass CarrierContractCase, name PROVIDER and supply
the few fixtures only the carrier can build. The base class is not collected
on its own: it carries no tag and PROVIDER is empty.
"""

from odoo.exceptions import UserError
from odoo.tests import TransactionCase

from odoo.addons.connect.models.carrier import (
    CARRIER_CAPABILITIES, CARRIER_REQUIRED,
)
from odoo.addons.connect.tools import carrier as neutral


class CarrierContractCase(TransactionCase):
    PROVIDER = None

    # One program per verb, so every verb is rendered at least once.
    PROGRAMS = (
        (neutral.Say('Hello.'),),
        (neutral.Play('https://example.com/hold.mp3'),),
        (neutral.Pause(2),),
        (neutral.Gather(event='gather', digits=1, timeout=5,
                        prompts=(neutral.Say('Press 1.'),)),),
        (neutral.Record(event='recording', max_seconds=60),),
        (neutral.Park(room='task-contract-1', wait_event='wait'),),
        (neutral.Dial(targets=('contract-agent',), timeout=30),),
        (neutral.Redirect(event='wait'),),
        (neutral.Leave(),),
        (neutral.Hangup(),),
    )

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Carrier = cls.env['connect.carrier']

    def setUp(self):
        super().setUp()
        if not self.PROVIDER:
            self.skipTest('the carrier contract runs in a carrier subclass')

    # ---- what a subclass supplies -------------------------------------
    def carrier_status_samples(self):
        """{raw status params: expected outcome}, covering every outcome."""
        raise NotImplementedError

    def carrier_unsigned_request(self):
        """An httprequest the carrier must refuse."""
        raise NotImplementedError

    def carrier_event_sample(self):
        """Webhook params of one event."""
        raise NotImplementedError

    # ---- the contract ---------------------------------------------------
    def test_required_methods(self):
        for name in CARRIER_REQUIRED:
            self.assertTrue(
                hasattr(self.Carrier, '_carrier_{}_{}'.format(name, self.PROVIDER)),
                '%s must implement %s' % (self.PROVIDER, name))
        self.assertIn(self.PROVIDER, self.Carrier.carrier_providers())

    def test_capabilities_match_methods(self):
        caps = self.Carrier.carrier_capabilities(self.PROVIDER)
        self.assertEqual(set(caps), set(CARRIER_CAPABILITIES))
        for cap, offered in caps.items():
            implemented = hasattr(
                self.Carrier, '_carrier_{}_{}'.format(cap, self.PROVIDER))
            if offered:
                self.assertTrue(implemented, '%s offered but not implemented' % cap)
            else:
                with self.assertRaisesRegex(UserError, 'does not offer'):
                    self.Carrier._carrier_call(cap, self.PROVIDER)

    def test_every_verb_renders(self):
        for program in self.PROGRAMS:
            body, mimetype = self.Carrier.carrier_render(self.PROVIDER, program)
            self.assertTrue(body, 'empty rendering of %r' % (program,))
            self.assertIsInstance(body, str)
            self.assertTrue(mimetype)

    def test_status_outcomes_cover_every_outcome(self):
        samples = self.carrier_status_samples()
        seen = set()
        for raw, expected in samples:
            event = self.Carrier.carrier_event(self.PROVIDER, raw)
            self.assertEqual(event.outcome, expected, raw)
            seen.add(event.outcome)
        self.assertEqual(seen, set(neutral.OUTCOMES))

    def test_unsigned_request_refused(self):
        self.assertFalse(self.Carrier.carrier_verify(
            self.PROVIDER, self.carrier_unsigned_request()))

    def test_event_replay_is_stable(self):
        params = self.carrier_event_sample()
        first = self.Carrier.carrier_event(self.PROVIDER, dict(params))
        second = self.Carrier.carrier_event(self.PROVIDER, dict(params))
        self.assertIsInstance(first, neutral.CarrierEvent)
        self.assertEqual(first, second)
