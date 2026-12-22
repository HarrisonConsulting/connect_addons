# -*- coding: utf-8 -*-
"""The carrier seam against a stand-in carrier, and core's carrier neutrality."""

import os
import re
from contextlib import ExitStack
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.connect.models.carrier import CARRIER_CAPABILITIES
from odoo.addons.connect.tools import carrier as neutral

from .carrier_contract import CarrierContractCase

_STATUS = {
    'up': 'answered', 'done': 'completed', 'engaged': 'busy',
    'unanswered': 'no_answer', 'broken': 'failed', 'withdrawn': 'canceled',
}
_OFFERED = ('park', 'hold_loop', 'offer_leg', 'gather')
_NARROWED = ('gather',)


def _render(self, program):
    return ''.join(type(verb).__name__ for verb in program), 'text/plain'


def _event(self, params):
    return neutral.CarrierEvent(
        kind='caller_status', leg_ref=params.get('leg'),
        outcome=_STATUS.get(params.get('status')), params=params)


def _narrow(self, provider, caps):
    if provider == 'contract':
        caps.update(dict.fromkeys(_NARROWED, False))
    return caps


@tagged('post_install', '-at_install')
class TestCarrierContract(CarrierContractCase):
    PROVIDER = 'contract'

    def setUp(self):
        super().setUp()
        cls = type(self.env['connect.carrier'])
        stack = ExitStack()
        methods = {
            '_carrier_verify_contract': lambda self, req: bool(req.get('signed')),
            '_carrier_event_contract': _event,
            '_carrier_render_contract': _render,
            '_carrier_agent_targets_contract': lambda self, user: ('contract-agent',),
            '_carrier_capabilities_narrow': _narrow,
        }
        methods.update({
            '_carrier_%s_contract' % cap: (lambda self, *a, cap=cap: cap)
            for cap in _OFFERED
        })
        for name, method in methods.items():
            stack.enter_context(patch.object(cls, name, method, create=True))
        stack.enter_context(patch.object(
            cls, 'carrier_providers', lambda self: ['contract']))
        self.addCleanup(stack.close)

    def carrier_status_samples(self):
        return [({'leg': 'L1', 'status': raw}, outcome)
                for raw, outcome in _STATUS.items()]

    def carrier_unsigned_request(self):
        return {'signed': False}

    def carrier_event_sample(self):
        return {'leg': 'L1', 'status': 'up'}

    def test_offered_capability_runs(self):
        self.assertEqual(self.Carrier._carrier_call('park', 'contract'), 'park')

    def test_narrowed_capability_refused(self):
        caps = self.Carrier.carrier_capabilities('contract')
        self.assertFalse(caps['gather'])
        self.assertTrue(caps['park'])
        with self.assertRaisesRegex(UserError, 'does not offer gather'):
            self.Carrier._carrier_call('gather', 'contract')

    def test_unknown_carrier_refused(self):
        with self.assertRaisesRegex(UserError, 'cannot carry'):
            self.Carrier.carrier_render('nowhere', ())
        self.assertFalse(any(
            self.Carrier.carrier_capabilities('nowhere').values()))
        self.assertEqual(
            set(self.Carrier.carrier_capabilities('nowhere')),
            set(CARRIER_CAPABILITIES))

    def test_event_rejects_unknown_outcome(self):
        with self.assertRaises(ValueError):
            neutral.CarrierEvent(kind='caller_status', outcome='ringing')
        with self.assertRaises(ValueError):
            neutral.CarrierEvent(kind='hello')


@tagged('post_install', '-at_install')
class TestCarrierNeutralCore(TransactionCase):
    """The queue and campaign engines in core name no carrier."""

    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    NEUTRAL_PATHS = (
        'models/carrier.py', 'tools/carrier.py',
        'models/queue', 'models/campaign',
        'controllers/queue_agent.py', 'controllers/queue_email.py',
        'controllers/queue_health.py', 'controllers/queue_supervisor.py',
        'controllers/queue_work.py', 'wizard/manage_partner_callout.py',
        'tests/carrier_contract.py',
    )
    CARRIER_WORDS = re.compile(r'twilio|twiml|voiceml|voicetel|apidaze|freeswitch', re.I)

    def _files(self):
        for rel in self.NEUTRAL_PATHS:
            path = os.path.join(self.ROOT, rel)
            self.assertTrue(os.path.exists(path), 'neutral path %s is gone' % rel)
            if os.path.isfile(path):
                yield path
            elif os.path.isdir(path):
                for base, _dirs, names in os.walk(path):
                    for name in names:
                        if name.endswith('.py'):
                            yield os.path.join(base, name)

    def test_no_carrier_names_in_neutral_core(self):
        hits = []
        for path in self._files():
            with open(path, encoding='utf-8') as fh:
                for number, line in enumerate(fh, 1):
                    if self.CARRIER_WORDS.search(line):
                        hits.append('%s:%s' % (os.path.relpath(path, self.ROOT), number))
        self.assertFalse(hits, 'carrier names in neutral core: %s' % ', '.join(hits))
