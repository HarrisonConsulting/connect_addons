# -*- coding: utf-8 -*-
"""Voice path regression test.

CRITICAL: verifies that the channel-handler dispatch introduced for
multi-channel support leaves the voice path unchanged. Voice tasks
should:
1. Resolve to connect.channel.handler.voice
2. handler.offer() delegates to dispatcher._dial_agent_for_reservation
   which routes via _dial_agent_standard / _dial_agent_for_bridge
3. Reservation lifecycle accept / close still works
"""

from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase5VoiceUnchanged(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({
            'name': 'P5 Voice Q',
            'task_channel': 'voice',
        })

    def test_voice_handler_resolves(self):
        handler = self.env['connect.dispatcher']._get_handler('voice')
        # Resolved handler is an empty AbstractModel recordset (falsy);
        # success is discriminated from the False failure sentinel by identity.
        self.assertIsNot(handler, False)
        self.assertEqual(handler._name, 'connect.channel.handler.voice')

    def test_voice_offer_delegates_to_legacy_dial(self):
        """B1 verification: handler.offer for a non-bridge voice task
        must call dispatcher._dial_agent_standard directly — NOT loop
        back through _dial_agent_for_reservation, which would recurse.

        We patch only _dial_agent_standard to record the call (so the
        Twilio HTTP path isn't actually invoked), but we DO NOT mock
        _dial_agent_for_reservation; the chain must reach standard
        through the real handler path.
        """
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'VOICE1',
            'provider': 'twilio',
        })
        Agent = self.env['connect.agent']
        agent = Agent.search([], limit=1)
        if not agent:
            self.skipTest('Need at least one agent')
        res = self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id,
            'agent_id': agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
        })
        handler = self.env['connect.channel.handler.voice']
        with patch.object(
                self.env['connect.dispatcher'].__class__,
                '_dial_agent_standard',
                return_value=True) as standard_mock:
            handler.offer(res)
        # is_bridge=False so the standard path must be taken.
        self.assertTrue(standard_mock.called)
        # Sanity: handler.offer must have invoked exactly one dial call,
        # not recursed (no infinite loop).
        self.assertEqual(standard_mock.call_count, 1)

    def test_voice_offer_no_recursion_real_dial_path(self):
        """B1 end-to-end verification — handler.offer must reach the
        REAL _dial_agent_standard. We mock the Twilio client only (so
        no HTTP), letting the dispatcher's real dial method execute.
        Without B1's fix, this would recurse infinitely and time out.
        """
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'VOICE_NORECURSE',
            'provider': 'twilio',
        })
        Agent = self.env['connect.agent']
        agent = Agent.search([], limit=1)
        if not agent or not agent.connect_user_id:
            self.skipTest('Need at least one agent with connect_user')
        res = self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id,
            'agent_id': agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
        })
        handler = self.env['connect.channel.handler.voice']
        # Patch only the Twilio client surface — the real dispatcher
        # method runs end-to-end. If B1 regresses, this recurses.
        with patch.object(
                self.env['connect.settings'].__class__,
                'get_client') as client_mock:
            client_mock.return_value.calls.create.return_value.sid = 'CA_TEST'
            try:
                handler.offer(res)
            except RecursionError:
                self.fail(
                    'B1 regression: voice handler.offer recursed via '
                    '_dial_agent_for_reservation')

    def test_voice_offer_for_bridge_uses_bridge_path(self):
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'VOICE2',
            'provider': 'twilio',
            'is_bridge': True,
        })
        Agent = self.env['connect.agent']
        agent = Agent.search([], limit=1)
        if not agent:
            self.skipTest('Need at least one agent')
        res = self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id,
            'agent_id': agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
        })
        handler = self.env['connect.channel.handler.voice']
        with patch.object(
                self.env['connect.dispatcher'].__class__,
                '_dial_agent_for_bridge',
                return_value=True) as bridge_mock:
            handler.offer(res)
        self.assertTrue(bridge_mock.called)

    def test_dispatcher_dial_routes_via_handler(self):
        """The dispatcher's _dial_agent_for_reservation routes through
        _get_handler — but voice still ends up at _dial_agent_standard.
        """
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'VOICE3',
            'provider': 'twilio',
        })
        Agent = self.env['connect.agent']
        agent = Agent.search([], limit=1)
        if not agent:
            self.skipTest('Need at least one agent')
        res = self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id,
            'agent_id': agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
        })
        with patch.object(
                self.env['connect.dispatcher'].__class__,
                '_dial_agent_standard',
                return_value=True) as standard_mock:
            self.env['connect.dispatcher']._dial_agent_for_reservation(res)
        self.assertTrue(standard_mock.called)
