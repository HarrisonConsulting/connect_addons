# -*- coding: utf-8 -*-
"""connect_portal message-handling tests.

The portal reuses connect_enqueue's chat/email controllers and bus. The
security-critical property is that the IDOR on the agent action routes
(chat resolve / email mark-done) is closed: a request may only act on a
task the caller actually holds. These tests pin that boundary down.
"""

import json

from odoo import Command
from odoo.tests import HttpCase, tagged


@tagged('post_install', '-at_install')
class TestPortalMessages(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({'friendly_name': 'Msg Domain', 'subdomain': 'msgdom'})
        cls.agent_a = cls._make_agent('Msg Agent A', 'msga@example.com', 'msgagenta')
        cls.agent_b = cls._make_agent('Msg Agent B', 'msgb@example.com', 'msgagentb')
        cls.chat_queue = cls.env['connect.queue'].create(
            {'name': 'Chat Q', 'task_channel': 'chat'})
        cls.email_queue = cls.env['connect.queue'].create(
            {'name': 'Email Q', 'task_channel': 'email'})
        # A chat task and an email task, both held by agent B.
        cls.chat_task = cls.env['connect.task'].create(
            {'queue_id': cls.chat_queue.id, 'assigned_agent_id': cls.agent_b.id})
        cls.email_task = cls.env['connect.task'].create(
            {'queue_id': cls.email_queue.id, 'assigned_agent_id': cls.agent_b.id})

    @classmethod
    def _make_agent(cls, name, login, username):
        user = cls.env['res.users'].create({
            'name': name, 'login': login, 'password': login,
            'group_ids': [Command.link(cls.env.ref('base.group_portal').id)],
        })
        cuser = cls.env['connect.user'].with_context(no_twilio_create=True).create(
            {'username': username, 'domain': cls.domain.id, 'user': user.id})
        return cls.env['connect.agent'].create(
            {'connect_user_id': cuser.id, 'is_portal': True})

    def _call(self, route, params):
        resp = self.url_open(
            route,
            data=json.dumps({'jsonrpc': '2.0', 'method': 'call', 'params': params}),
            headers={'Content-Type': 'application/json'})
        self.assertEqual(resp.status_code, 200)
        return resp.json().get('result') or {}

    def test_chat_resolve_forbidden_for_non_owner(self):
        """Agent A cannot resolve agent B's chat task (IDOR closed)."""
        self.authenticate('msga@example.com', 'msga@example.com')
        res = self._call('/connect_enqueue/chat/resolve',
                         {'task_id': self.chat_task.id})
        self.assertFalse(res.get('success'))
        self.assertEqual(res.get('error'), 'forbidden')

    def test_chat_resolve_allowed_for_owner(self):
        """Agent B (the holder) passes the ownership gate (no reservation →
        noop, but not forbidden)."""
        self.authenticate('msgb@example.com', 'msgb@example.com')
        res = self._call('/connect_enqueue/chat/resolve',
                         {'task_id': self.chat_task.id})
        self.assertTrue(res.get('success'))

    def test_email_mark_done_forbidden_for_non_owner(self):
        self.authenticate('msga@example.com', 'msga@example.com')
        res = self._call('/connect_enqueue/email/mark_done',
                         {'task_id': self.email_task.id})
        self.assertFalse(res.get('success'))
        self.assertEqual(res.get('error'), 'forbidden')

    def test_email_mark_read_forbidden_for_non_owner(self):
        self.authenticate('msga@example.com', 'msga@example.com')
        res = self._call('/connect_enqueue/email/mark_read',
                         {'task_id': self.email_task.id})
        self.assertEqual(res.get('error'), 'forbidden')

    def test_action_forbidden_for_user_without_agent(self):
        """A logged-in user with no connect.agent holds no task → forbidden
        (caller_owns_task fails closed)."""
        self.env['res.users'].create({
            'name': 'No Agent', 'login': 'noagent@example.com',
            'password': 'noagent@example.com',
            'group_ids': [Command.link(self.env.ref('base.group_portal').id)],
        })
        self.env.flush_all()
        self.authenticate('noagent@example.com', 'noagent@example.com')
        res = self._call('/connect_enqueue/chat/resolve',
                         {'task_id': self.chat_task.id})
        self.assertEqual(res.get('error'), 'forbidden')

    def test_console_renders_with_message_panels(self):
        self.authenticate('msgb@example.com', 'msgb@example.com')
        resp = self.url_open('/connect-portal/console')
        self.assertEqual(resp.status_code, 200)
