# -*- coding: utf-8 -*-
"""A-08 regression: Twilio-facing webhook handlers must RE-RAISE transient
PG concurrency errors instead of swallowing them into a 200.

Every ``type='http'`` route in this module dispatches under
``odoo.service.model.retrying`` (odoo/http.py, rw path), so an escaping
member of ``PG_CONCURRENCY_EXCEPTIONS_TO_RETRY`` — serialization_failure
(40001), deadlock_detected (40P01), lock_not_available (55P03) — is
replayed up to 5 times on a fresh transaction. A broad ``except
Exception: log; return ''`` defeats that: the state transition is lost
AND the transaction is left aborted, so commit either silently rolls
back (Twilio sees 200, queue state gone) or a later statement raises a
NON-retryable InFailedSqlTransaction (the production 500s on
/twilio/webhook/queue/task_conference_status).

Genuine (non-concurrency) failures must KEEP the log-and-degrade
behaviour — Twilio should still get its graceful TwiML/200.
"""

from unittest.mock import MagicMock, patch
from types import SimpleNamespace
from datetime import timedelta

import psycopg2.errors

from odoo import fields
from odoo.tests import TransactionCase, tagged

from odoo.addons.connect_twilio.controllers.queue_webhooks import (
    QueueWebhookController,
)
from odoo.addons.connect_twilio.controllers import (
    queue_conversations as conversations_module,
)
from odoo.addons.connect_twilio.controllers.queue_conversations import (
    ConnectConversationsController,
)


@tagged('post_install', '-at_install')
class TestWebhookConcurrencyReraise(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # A queue with NO enrolled agents keeps create-time dispatch a
        # no-op (no Twilio dial), so tasks stay hermetic to the test.
        cls.queue = cls.env['connect.queue'].create({
            'name': 'A08 Q', 'task_channel': 'voice',
        })
        cls.Task = cls.env['connect.task'].sudo()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True).create({
                'friendly_name': 'A08 Domain',
                'subdomain': 'a08q',
            })
        user = cls.env['connect.user'].with_context(
            no_twilio_create=True).create({
                'username': 'a08agent',
                'domain': cls.domain.id,
                'sip_enabled': False,
                'client_enabled': True,
            })
        cls.agent = cls.env['connect.agent'].create({
            'connect_user_id': user.id,
        })

    def _task_with_reservation(self, caller_sid, res_state):
        now = fields.Datetime.now()
        task = self.Task.create({
            'queue_id': self.queue.id,
            'caller_sid': caller_sid,
        })
        res = self.env['connect.task.reservation'].create({
            'task_id': task.id,
            'agent_id': self.agent.id,
            'state': res_state,
            'offered_at': now,
            'timeout_at': now + timedelta(seconds=30),
        })
        task.write({
            'state': 'assigned' if res_state == 'accepted' else 'offered',
            'current_reservation_id': res.id,
        })
        return task, res

    # ------------------------------------------------------------------
    # task_conference_status — the production evidence site (75 of 118
    # non-200 webhook responses were 500s on this route)
    # ------------------------------------------------------------------
    def test_task_conference_status_reraises_deadlock(self):
        """A DeadlockDetected inside the conference-exit handling must
        escape the route so service.model.retrying replays the request."""
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_a08_route'})
        ctrl = QueueWebhookController()
        kw = {
            'FriendlyName': f'task-abcd1234-{task.id}',
            'ConferenceSid': 'CF_a08',
            'StatusCallbackEvent': 'participant-leave',
            'CallSid': 'CA_a08_route',
        }
        with patch.object(QueueWebhookController, 'check_signature',
                          return_value=True), \
                patch.object(QueueWebhookController, '_webhook_env',
                             return_value=self.env), \
                patch.object(QueueWebhookController,
                             '_handle_caller_conference_exit',
                             side_effect=psycopg2.errors.DeadlockDetected()):
            with self.assertRaises(psycopg2.errors.DeadlockDetected):
                ctrl.task_conference_status(**kw)

    def test_task_conference_status_still_swallows_genuine_errors(self):
        """The log-and-200 contract for NON-concurrency failures is
        preserved: Twilio must not see an error page for a real bug."""
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_a08_route2'})
        ctrl = QueueWebhookController()
        kw = {
            'FriendlyName': f'task-abcd1234-{task.id}',
            'ConferenceSid': 'CF_a08b',
            'StatusCallbackEvent': 'participant-leave',
            'CallSid': 'CA_a08_route2',
        }
        with patch.object(QueueWebhookController, 'check_signature',
                          return_value=True), \
                patch.object(QueueWebhookController, '_webhook_env',
                             return_value=self.env), \
                patch.object(QueueWebhookController,
                             '_handle_caller_conference_exit',
                             side_effect=ValueError('genuine bug')):
            resp = ctrl.task_conference_status(**kw)
        # The handler returns a bare '' but @route wraps it, so assert the
        # contract (200 + empty body) rather than string identity. This is the
        # only test here that inspects a return value; the rest assertRaises.
        self.assertEqual(getattr(resp, 'status_code', 200), 200)
        body = resp.get_data(as_text=True) if hasattr(resp, 'get_data') else resp
        self.assertEqual(body, '')

    # ------------------------------------------------------------------
    # _handle_caller_conference_exit — finalize path (reservation._close)
    # ------------------------------------------------------------------
    def test_conference_exit_finalize_reraises_from_close(self):
        """A concurrency error in res._close('completed') must propagate;
        swallowed, the connected task strands in 'assigned' forever."""
        task, res = self._task_with_reservation('CA_a08_close', 'accepted')
        ctrl = QueueWebhookController()
        with patch.object(type(self.env['connect.task.reservation']),
                          '_close',
                          side_effect=psycopg2.errors.SerializationFailure()):
            with self.assertRaises(psycopg2.errors.SerializationFailure):
                ctrl._handle_caller_conference_exit(
                    self.env, task, 'CA_a08_close', 'participant-leave')

    # ------------------------------------------------------------------
    # _handle_agent_join — accept path (reservation._accept)
    # ------------------------------------------------------------------
    def test_agent_join_reraises_from_accept(self):
        """A concurrency error in _accept must NOT demote the winning leg
        to won=False (which kicks the agent from the conference)."""
        task, res = self._task_with_reservation('CA_a08_accept', 'offered')
        self.env['connect.channel'].sudo().create({
            'sid': 'CA_a08_agentleg',
            'is_queue_agent_dial': True,
            'queue_entry_id': task.id,
            'reservation_id': res.id,
        })
        ctrl = QueueWebhookController()
        with patch.object(type(self.env['connect.task.reservation']),
                          '_accept',
                          side_effect=psycopg2.errors.DeadlockDetected()):
            with self.assertRaises(psycopg2.errors.DeadlockDetected):
                ctrl._handle_agent_join(
                    self.env, MagicMock(), 'CF_a08_acc', 'CA_a08_agentleg',
                    task)

    # ------------------------------------------------------------------
    # conversations_state_updated — handler.close (chat/sms close path)
    # ------------------------------------------------------------------
    def test_conversations_state_updated_reraises_from_close(self):
        """Same deadlock class as the voice close path: handler.close
        raising a concurrency error must escape the route."""
        chat_queue = self.env['connect.queue'].create({
            'name': 'A08 Chat Q', 'task_channel': 'chat',
        })
        now = fields.Datetime.now()
        task = self.Task.create({
            'queue_id': chat_queue.id,
            'caller_sid': 'CH_a08_conv',
            'twilio_conversation_sid': 'CH_a08_conv',
        })
        res = self.env['connect.task.reservation'].create({
            'task_id': task.id,
            'agent_id': self.agent.id,
            'state': 'accepted',
            'offered_at': now,
            'timeout_at': now + timedelta(seconds=30),
        })
        task.write({'state': 'assigned', 'current_reservation_id': res.id})
        self.env['connect.conversation.session'].sudo().create({
            'task_id': task.id,
            'twilio_conversation_sid': 'CH_a08_conv',
            'customer_identity': 'cust-a08',
            'state': 'open',
            'started_at': now,
            'last_activity_at': now,
        })
        handler = MagicMock()
        handler.close.side_effect = psycopg2.errors.DeadlockDetected()
        fake_request = SimpleNamespace(
            env=self.env,
            make_response=lambda body, status=200: (body, status),
        )
        ctrl = ConnectConversationsController()
        with patch.object(conversations_module, 'request', fake_request), \
                patch.object(ConnectConversationsController, '_verify_twilio',
                             return_value=True), \
                patch.object(type(self.env['connect.dispatcher']),
                             '_get_handler', return_value=handler):
            with self.assertRaises(psycopg2.errors.DeadlockDetected):
                ctrl.conversations_state_updated(
                    ConversationSid='CH_a08_conv', State='closed')
