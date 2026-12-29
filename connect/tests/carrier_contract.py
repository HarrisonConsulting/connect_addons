# -*- coding: utf-8 -*-
"""What every carrier owes core.

A carrier's own tests subclass CarrierAnswersCase and name PROVIDER: every step
of the contract is implemented or answered, and never both. A carrier that
carries queues also subclasses CarrierContractCase and supplies the few
fixtures only it can build. The base classes are not collected on their own:
they carry no tag and PROVIDER is empty.
"""

from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase

from odoo.addons.connect.models.carrier import (
    CARRIER_ACTIONS, CARRIER_CAPABILITIES, CARRIER_REQUIRED,
)
from odoo.addons.connect.tools import carrier as neutral
from odoo.addons.connect.tools.carrier_contract import method_name

from . import carrier_source


class CarrierAnswersCase(TransactionCase):
    # Each carrier's case runs the contract's tests as its own.
    allow_inherited_tests_method = True
    PROVIDER = None

    def setUp(self):
        super().setUp()
        if not self.PROVIDER:
            self.skipTest('the carrier contract runs in a carrier subclass')
        self.source = carrier_source.read()
        self.assertIn(self.PROVIDER, self.source.carriers,
                      '%s has no %s' % (self.PROVIDER, carrier_source.ANSWERS))

    def test_every_step_is_implemented_or_answered(self):
        self.assertFalse([
            '%s %s: %s' % (problem.rule, problem.where, problem.text)
            for problem in self.source.problems() if problem.provider == self.PROVIDER])

    def test_the_registry_takes_what_the_source_takes(self):
        """Every step the source implements is there to call once the carrier is installed."""
        carrier = self.source.carriers[self.PROVIDER]
        Carrier, Channel = self.env['connect.carrier'], self.env['connect.channel']
        features = Carrier._carrier_features(self.PROVIDER)
        for step in self.source.steps:
            if step.kind == 'transport' or (
                    step.needs != 'connect' and step.entry.rpartition('.')[0] not in self.env):
                continue
            if step.kind == 'feature':
                taken = step.name in features
            else:
                taken = hasattr(Channel if step.kind == 'softphone' else Carrier,
                                method_name(step.name, self.PROVIDER))
            self.assertEqual(taken, self.source.takes(carrier, step), step.name)


class CarrierContractCase(TransactionCase):
    # Each carrier's case runs the contract's tests as its own.
    allow_inherited_tests_method = True
    PROVIDER = None

    # One program per verb, with the feature the verb needs, so every verb
    # a carrier offers is rendered at least once.
    PROGRAMS = (
        (None, (neutral.Say('Hello.'),)),
        (None, (neutral.Play('https://example.com/hold.mp3'),)),
        (None, (neutral.Pause(2),)),
        ('gather', (neutral.Gather(event='gather', digits=1, timeout=5,
                                   prompts=(neutral.Say('Press 1.'),)),)),
        ('voicemail', (neutral.Record(event='recording', max_seconds=60),)),
        ('park', (neutral.Park(room='task-contract-1', wait_event='wait'),)),
        (None, (neutral.Dial(targets=('contract-agent',), timeout=30),)),
        (None, (neutral.Redirect(event='wait'),)),
        (None, (neutral.Leave(),)),
        (None, (neutral.Hangup(),)),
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

    def carrier_caller_hangup_sample(self, leg_ref):
        """Webhook params of the caller on `leg_ref` hanging up."""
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
        features = self.Carrier._carrier_features(self.PROVIDER)
        for cap, offered in caps.items():
            if offered and cap in CARRIER_ACTIONS:
                self.assertTrue(
                    hasattr(self.Carrier, '_carrier_{}_{}'.format(cap, self.PROVIDER)),
                    '%s offered but not implemented' % cap)
            elif offered:
                self.assertIn(cap, features, '%s offered but not listed' % cap)
            else:
                with self.assertRaisesRegex(UserError, 'does not offer'):
                    self.Carrier.carrier_require(cap, self.PROVIDER)

    def test_every_verb_renders(self):
        caps = self.Carrier.carrier_capabilities(self.PROVIDER)
        for feature, program in self.PROGRAMS:
            if feature and not caps[feature]:
                continue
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

    def test_caller_hangup_replayed_abandons_once(self):
        """The same hangup delivered twice abandons the holding task once."""
        leg = 'contract-caller-leg'
        queue = self.env['connect.queue'].create({
            'name': 'Contract Q', 'task_channel': 'voice'})
        with patch.object(type(self.env['connect.dispatcher']),
                          'dispatch_task', return_value=False):
            task = self.env['connect.task'].sudo().create({
                'queue_id': queue.id, 'caller_sid': leg, 'state': 'pending'})
        Task = self.env['connect.task']
        params = self.carrier_caller_hangup_sample(leg)
        first = Task.on_carrier_event(
            self.PROVIDER, self.Carrier.carrier_event(self.PROVIDER, dict(params)))
        self.assertEqual(first, 'abandoned')
        abandoned_at = task.abandoned_at
        self.assertTrue(abandoned_at)
        second = Task.on_carrier_event(
            self.PROVIDER, self.Carrier.carrier_event(self.PROVIDER, dict(params)))
        self.assertFalse(second, 'a replayed hangup must change nothing')
        task.invalidate_recordset()
        self.assertEqual(task.state, 'abandoned')
        self.assertEqual(task.abandoned_at, abandoned_at)
