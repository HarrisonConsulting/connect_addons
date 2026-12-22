# -*- coding: utf-8 -*-
"""Workflow rule engine unit tests.

Coverage:
  - default priority (no rules)
  - priority_boost effect
  - aging linear and capped
  - terminal rule halts further evaluation
  - priority floor / ceiling
  - global workflow runs after per-queue
  - rule self-reference rejection
  - simulation purity
"""

from datetime import timedelta

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase3Workflow(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.queue = cls.env['connect.queue'].create({'name': 'P3 Q'})
        cls.workflow = cls.env['connect.workflow'].create({
            'name': 'P3 Workflow',
            'aging_enabled': False,  # default-off so per-test enables it
        })
        cls.queue.write({'workflow_id': cls.workflow.id})
        cls.engine = cls.env['connect.workflow']

    def _make_task(self, **vals):
        defaults = {
            'queue_id': self.queue.id,
            'caller_sid': 'CSp3test',
        }
        defaults.update(vals)
        return self.env['connect.task'].create(defaults)

    # ------------------------------------------------------------------
    # Default behaviour — no rules
    # ------------------------------------------------------------------
    def test_default_priority_is_zero(self):
        task = self._make_task(caller_sid='CSdefault')
        priority, trace, fx = self.engine._compute_effective_priority(task)
        self.assertEqual(priority, 0)
        # No rule entries; aging disabled.
        self.assertFalse([t for t in trace if t.get('rule_id')])

    # ------------------------------------------------------------------
    # priority_boost effect
    # ------------------------------------------------------------------
    def test_priority_boost_effect(self):
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'Boost +50',
            'condition_domain': '[]',  # always-fire
            'priority_boost': 50,
        })
        task = self._make_task(caller_sid='CSboost')
        priority, _trace, _fx = self.engine._compute_effective_priority(task)
        self.assertEqual(priority, 50)

    # ------------------------------------------------------------------
    # Aging
    # ------------------------------------------------------------------
    def test_aging_increments_priority(self):
        self.workflow.write({
            'aging_enabled': True,
            'aging_period_seconds': 60,
            'aging_step': 10,
            'aging_max_boost': 1000,
        })
        old = fields.Datetime.now() - timedelta(seconds=300)
        task = self._make_task(caller_sid='CSaging1', entered_at=old)
        priority, _trace, _fx = self.engine._compute_effective_priority(task)
        # 5 minutes / 60s period * step 10 = 50.
        self.assertGreaterEqual(priority, 50)

    def test_aging_capped(self):
        self.workflow.write({
            'aging_enabled': True,
            'aging_period_seconds': 60,
            'aging_step': 10,
            'aging_max_boost': 20,
        })
        very_old = fields.Datetime.now() - timedelta(seconds=600)  # 10 min
        task = self._make_task(caller_sid='CSagingcap', entered_at=very_old)
        priority, _trace, _fx = self.engine._compute_effective_priority(task)
        self.assertLessEqual(priority, 20)

    # ------------------------------------------------------------------
    # Terminal rule
    # ------------------------------------------------------------------
    def test_terminal_rule_halts_evaluation(self):
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'First',
            'sequence': 10,
            'condition_domain': '[]',
            'priority_boost': 5,
            'terminal': True,
        })
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'Should Not Fire',
            'sequence': 20,
            'condition_domain': '[]',
            'priority_boost': 100,
        })
        task = self._make_task(caller_sid='CSterm')
        priority, trace, _fx = self.engine._compute_effective_priority(task)
        self.assertEqual(priority, 5)
        # Trace should only show the first rule.
        rule_names = [t['rule_name'] for t in trace if t.get('rule_id')]
        self.assertIn('First', rule_names)
        self.assertNotIn('Should Not Fire', rule_names)

    # ------------------------------------------------------------------
    # Floor / ceiling
    # ------------------------------------------------------------------
    def test_priority_floor_clamps_up(self):
        # Explicit `has_priority_floor` toggle; 0 is a legitimate value.
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'Floor 50',
            'condition_domain': '[]',
            'priority_boost': 0,
            'has_priority_floor': True,
            'set_priority_floor': 50,
        })
        task = self._make_task(caller_sid='CSfloor')
        priority, _trace, _fx = self.engine._compute_effective_priority(task)
        self.assertGreaterEqual(priority, 50)

    def test_priority_ceiling_clamps_down(self):
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'Big Boost',
            'sequence': 10,
            'condition_domain': '[]',
            'priority_boost': 200,
        })
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'Ceiling 50',
            'sequence': 20,
            'condition_domain': '[]',
            'has_priority_ceiling': True,
            'set_priority_ceiling': 50,
        })
        task = self._make_task(caller_sid='CSceil')
        priority, _trace, _fx = self.engine._compute_effective_priority(task)
        self.assertLessEqual(priority, 50)

    def test_priority_floor_zero_is_a_legitimate_value(self):
        # S7 regression: zero must not be silently treated as "unset".
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'Zero Floor',
            'condition_domain': '[]',
            'priority_boost': -10,
            'has_priority_floor': True,
            'set_priority_floor': 0,
        })
        task = self._make_task(caller_sid='CSfloor0', priority=0)
        priority, _trace, _fx = self.engine._compute_effective_priority(task)
        # Floor at 0 prevents negative priority.
        self.assertEqual(priority, 0)

    # ------------------------------------------------------------------
    # Global workflow
    # ------------------------------------------------------------------
    def test_global_workflow_runs_after_queue(self):
        global_wf = self.env['connect.workflow'].create({
            'name': 'Global P3 Test',
            'is_global': True,
            'aging_enabled': False,
        })
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'Queue Rule',
            'sequence': 10,
            'condition_domain': '[]',
            'priority_boost': 10,
        })
        self.env['connect.workflow.rule'].create({
            'workflow_id': global_wf.id,
            'name': 'Global Rule',
            'sequence': 10,
            'condition_domain': '[]',
            'priority_boost': 100,
        })
        task = self._make_task(caller_sid='CSglob')
        priority, trace, _fx = self.engine._compute_effective_priority(task)
        # Both fire; queue first then global.
        rule_order = [t['rule_name']
                      for t in trace if t.get('rule_id')]
        self.assertEqual(rule_order, ['Queue Rule', 'Global Rule'])
        self.assertEqual(priority, 110)

    # ------------------------------------------------------------------
    # Validators
    # ------------------------------------------------------------------
    def test_rule_self_reference_rejected_overflow(self):
        with self.assertRaises(ValidationError):
            self.env['connect.workflow.rule'].create({
                'workflow_id': self.workflow.id,
                'name': 'Bad Overflow',
                'condition_domain': '[]',
                'additional_eligible_queue_ids': [(6, 0, [self.queue.id])],
            })

    def test_rule_self_reference_rejected_move(self):
        with self.assertRaises(ValidationError):
            self.env['connect.workflow.rule'].create({
                'workflow_id': self.workflow.id,
                'name': 'Bad Move',
                'condition_domain': '[]',
                'move_to_queue_id': self.queue.id,
            })

    def test_rule_invalid_domain_rejected(self):
        with self.assertRaises(ValidationError):
            self.env['connect.workflow.rule'].create({
                'workflow_id': self.workflow.id,
                'name': 'Bad Domain',
                'condition_domain': 'not-a-list',
            })

    def test_floor_ceiling_validator(self):
        # Validator only fires when BOTH toggles are enabled.
        with self.assertRaises(ValidationError):
            self.env['connect.workflow.rule'].create({
                'workflow_id': self.workflow.id,
                'name': 'Inverted',
                'condition_domain': '[]',
                'has_priority_floor': True,
                'set_priority_floor': 100,
                'has_priority_ceiling': True,
                'set_priority_ceiling': 50,
            })

    def test_global_no_move_to_queue(self):
        global_wf = self.env['connect.workflow'].create({
            'name': 'Global No Move',
            'is_global': True,
        })
        other_q = self.env['connect.queue'].create({'name': 'Other'})
        with self.assertRaises(ValidationError):
            self.env['connect.workflow.rule'].create({
                'workflow_id': global_wf.id,
                'name': 'Bad Global Move',
                'condition_domain': '[]',
                'move_to_queue_id': other_q.id,
            })

    # ------------------------------------------------------------------
    # Simulation purity
    # ------------------------------------------------------------------
    def test_simulation_writes_no_data(self):
        self.env['connect.workflow.rule'].create({
            'workflow_id': self.workflow.id,
            'name': 'SimRule',
            'condition_domain': '[]',
            'priority_boost': 75,
        })
        task = self._make_task(caller_sid='CSsim')
        # Capture before-state.
        before_priority = task.effective_priority
        before_trace = task.priority_trace
        result = self.workflow.simulate(task.id)
        # Simulation returned a non-zero priority.
        self.assertEqual(result['priority'], 75)
        # Task state unchanged.
        task.invalidate_recordset()
        self.assertEqual(task.effective_priority, before_priority)
        self.assertEqual(task.priority_trace, before_trace)
