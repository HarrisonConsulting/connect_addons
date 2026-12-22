# -*- coding: utf-8 -*-
"""Callback offer eligibility tests."""

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase4CallbackOffer(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({
            'name': 'P4 CO Q',
            'callback_offer_threshold_seconds': 60,
        })
        # Default workflow auto-seeded by queue.create.
        cls.workflow = cls.queue.workflow_id

    def test_offer_callback_rule_sets_eligibility(self):
        """A rule with offer_callback=True sets task.callback_offer_eligible."""
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'always offer',
            'condition_domain': '[]',
            'offer_callback': True,
        })
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSco',
        })
        # Engine ran on create.
        self.assertTrue(task.callback_offer_eligible)

    def test_offer_callback_idempotent(self):
        """Re-evaluating the same rule does not re-trigger the INFO log
        We assert state, not log volume here — the no-op path is exercised."""
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'always offer',
            'condition_domain': '[]',
            'offer_callback': True,
        })
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSco-idem',
        })
        self.assertTrue(task.callback_offer_eligible)
        # Re-apply.
        self.env['connect.workflow'].apply_workflow_to_task(task)
        self.assertTrue(task.callback_offer_eligible)

    def test_no_rule_no_eligibility(self):
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id,
            'caller_sid': 'CSco-nor',
        })
        self.assertFalse(task.callback_offer_eligible)
