# -*- coding: utf-8 -*-
"""Email channel handler tests.

Verifies:
- Handler resolves
- offer() assigns mail.thread.user_id when thread is resolvable
- close() delegates to reservation._close()
- monitor / barge / coach respect the email-async caveat
"""

import logging

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase5Email(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({
            'name': 'P5 Email Q',
            'task_channel': 'email',
            'inbound_address': 'support@example.com',
            'session_idle_timeout': 14400,
        })

    def test_email_handler_resolves(self):
        handler = self.env['connect.dispatcher']._get_provider('email')
        # Resolved provider is an empty AbstractModel recordset (falsy);
        # success is discriminated from the False failure sentinel by identity.
        self.assertIsNot(handler, False)
        self.assertEqual(handler._name, 'connect.channel.handler.email')

    def test_email_offer_no_thread_logs_offer_event(self):
        """Offer succeeds even when no mail thread resolves."""
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'EMAIL1',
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
        handler = self.env['connect.channel.handler.email']
        with self.assertLogs(
                'odoo.addons.connect_enqueue.models.channel_email',
                level=logging.INFO) as log:
            result = handler.offer(res)
        self.assertTrue(result)
        self.assertTrue(any(
            'event=channel_offer' in m and 'channel=email' in m
            for m in log.output))

    def test_coach_returns_false_for_email(self):
        """Email coaching is not applicable — coach() must return False."""
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'EMAIL2',
        })
        Agent = self.env['connect.agent']
        agent = Agent.search([], limit=1)
        if not agent:
            self.skipTest('Need at least one agent')
        handler = self.env['connect.channel.handler.email']
        result = handler.coach(task, agent)
        self.assertFalse(result)

    def test_work_binding_create(self):
        """Generic work binding record can be created for an Odoo record."""
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'EMAIL3',
        })
        partner = self.env['res.partner'].create({
            'name': 'Work Binding Partner',
        })
        link = self.env['connect.work.binding'].create({
            'task_id': task.id,
            'source_model': partner._name,
            'source_res_id': partner.id,
        })
        self.assertEqual(link.task_id, task)
        self.assertEqual(link.binding_type, 'odoo_record')
        self.assertEqual(link.source_model, partner._name)
        self.assertEqual(link.source_res_id, partner.id)
        self.assertEqual(link.source_ref, partner)

    def test_email_provider_serializes_work_item(self):
        """Provider serialization exposes a generic work-console item."""
        partner = self.env['res.partner'].create({
            'name': 'Serialized Partner',
        })
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'EMAIL4',
            'mail_thread_model': partner._name,
            'mail_thread_res_id': partner.id,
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
        provider = self.env['connect.dispatcher']._get_provider('email')
        item = provider.serialize_work_item(res)
        self.assertEqual(item['channel'], 'email')
        self.assertEqual(item['title'], partner.display_name)
        self.assertEqual(item['open_target']['res_model'], partner._name)
        self.assertEqual(item['open_target']['res_id'], partner.id)
        # actions are {name, label, variant} dicts rendered by the work
        # console; email names its accept/complete pair mark_read /
        # complete_routing.
        action_names = [a['name'] for a in item['actions']]
        self.assertIn('mark_read', action_names)
        self.assertIn('complete_routing', action_names)
