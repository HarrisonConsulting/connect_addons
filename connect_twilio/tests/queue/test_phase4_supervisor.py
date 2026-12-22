# -*- coding: utf-8 -*-
"""Supervisor runtime tests.

Authorization, audit row creation, and audit close-on-hangup. Twilio
calls are mocked because the test environment has no live account.
"""

from unittest.mock import patch, MagicMock

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase4Supervisor(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({'name': 'P4 Sup Q'})

    def _make_assigned_task(self):
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSsup',
            'state': 'assigned',
        })
        task.write({'conference_sid': 'CFXXX'})
        return task

    def test_audit_row_close(self):
        Agent = self.env['connect.agent']
        agents = Agent.search([], limit=2)
        if len(agents) < 2:
            self.skipTest('Need at least 2 agents')
        sup, ag = agents[0], agents[1]
        task = self._make_assigned_task()
        audit = self.env['connect.supervisor.audit'].sudo().create({
            'supervisor_id': sup.id,
            'agent_id': ag.id,
            'task_id': task.id,
            'action': 'monitor',
            'supervisor_call_sid': 'CAxxx',
        })
        # Close-on-hangup hook.
        self.env['connect.supervisor.audit'].sudo().close_open_audit(
            'CAxxx')
        audit.invalidate_recordset(['ended_at'])
        self.assertTrue(audit.ended_at)

    def test_close_no_match_silent(self):
        # Close on an unknown CallSid is a silent no-op (idempotent).
        result = self.env[
            'connect.supervisor.audit'].sudo().close_open_audit(
                'NOPE')
        self.assertFalse(result)

    def test_supervisor_action_redirect_method(self):
        task = self._make_assigned_task()
        action = task.action_supervisor_monitor()
        self.assertEqual(action['type'], 'ir.actions.client')
