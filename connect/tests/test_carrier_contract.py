# -*- coding: utf-8 -*-
"""The carrier seam against a stand-in carrier, and core's carrier neutrality."""

import os
import re
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.connect.models.carrier import CARRIER_CAPABILITIES
from odoo.addons.connect.tools import carrier as neutral

from .carrier_contract import CarrierContractCase

_STATUS = {
    'up': 'answered', 'done': 'completed', 'engaged': 'busy',
    'unanswered': 'no_answer', 'broken': 'failed', 'withdrawn': 'canceled',
}
_ACTIONS = ('hold_loop', 'offer_leg', 'redirect_leg', 'leg_state')
_FEATURES = ('park', 'gather')
_NARROWED = ('gather',)


def _render(self, program):
    return ''.join(type(verb).__name__ for verb in program), 'text/plain'


def _event(self, params, kind=None):
    return neutral.CarrierEvent(
        kind=kind or 'caller_status', leg_ref=params.get('leg'),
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
        methods['_carrier_features_contract'] = lambda self: _FEATURES
        self.calls = []

        def action(cap):
            def run(carrier, *args):
                self.calls.append((cap,) + args)
                if cap == 'hold_loop':
                    return args[2]
                if cap == 'redirect_leg':
                    return True
                return cap
            return run
        methods.update({
            '_carrier_%s_contract' % cap: action(cap) for cap in _ACTIONS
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

    def carrier_caller_hangup_sample(self, leg_ref):
        return {'leg': leg_ref, 'status': 'done'}

    def test_offered_capability_runs(self):
        program = (neutral.Pause(5), neutral.Redirect())
        task = self.env['connect.task']
        self.assertEqual(
            self.Carrier._carrier_call('hold_loop', 'contract', task, 'hold', program, {}),
            program)
        self.assertEqual(self.calls, [('hold_loop', task, 'hold', program, {})])

    def test_narrowed_capability_refused(self):
        caps = self.Carrier.carrier_capabilities('contract')
        self.assertFalse(caps['gather'])
        self.assertTrue(caps['park'])
        with self.assertRaisesRegex(UserError, 'does not offer gather'):
            self.Carrier.carrier_require('gather', 'contract')
        with self.assertRaisesRegex(UserError, 'not an action'):
            self.Carrier._carrier_call('park', 'contract')

    def test_overflow_is_decided_by_the_queue(self):
        """A caller held past the queue's maximum wait times out, and the
        carrier is only asked to move the leg and render the hold."""
        queue = self.env['connect.queue'].create({
            'name': 'Contract overflow', 'task_channel': 'voice',
            'max_wait_time': 30, 'overflow_action': 'hangup'})
        with patch.object(type(self.env['connect.dispatcher']),
                          'dispatch_task', return_value=False):
            task = self.env['connect.task'].sudo().create({
                'queue_id': queue.id, 'caller_sid': 'contract-hold',
                'state': 'pending',
                'entered_at': fields.Datetime.now() - timedelta(seconds=60)})
        with patch.object(type(task), '_carrier_provider', lambda self: 'contract'):
            hold = queue.on_hold('contract', task)
        self.assertEqual(hold, (neutral.Pause(5), neutral.Redirect()))
        self.assertEqual(task.state, 'timed_out')
        self.assertEqual(
            [call[0] for call in self.calls], ['redirect_leg', 'hold_loop'])
        self.assertEqual(self.calls[0][2], 'overflow')
        self.assertEqual(self.calls[0][3], queue._redirect_program(task, 'overflow'))
        self.assertEqual(self.calls[1][2], 'overflow')
        self.assertEqual(self.calls[1][3], hold)

    def test_redirected_caller_with_a_live_leg_keeps_holding(self):
        """Leaving the room right after the queue moved the caller out is not
        an abandonment while the carrier says the leg is live."""
        queue = self.env['connect.queue'].create({
            'name': 'Contract redirect', 'task_channel': 'voice'})
        with patch.object(type(self.env['connect.dispatcher']),
                          'dispatch_task', return_value=False):
            task = self.env['connect.task'].sudo().create({
                'queue_id': queue.id, 'caller_sid': 'contract-moved',
                'state': 'pending',
                'caller_redirected_at': fields.Datetime.now()})
        name = task._ensure_conference_name()
        event = neutral.CarrierEvent(
            kind='participant_left', leg_ref='contract-moved', room_name=name)
        self.assertFalse(self.env['connect.task'].on_carrier_event('contract', event))
        self.assertEqual(task.state, 'pending')
        self.assertEqual(self.calls, [('leg_state', 'contract-moved')])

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
        'models/carrier.py', 'tools/carrier.py', 'tools/carrier_contract.py',
        'models/queue', 'models/callout',
        'controllers/queue_agent.py', 'controllers/queue_email.py',
        'controllers/queue_health.py', 'controllers/queue_supervisor.py',
        'controllers/queue_work.py', 'wizard/manage_partner_callout.py',
        'tests/carrier_contract.py', 'tests/carrier_source.py',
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
