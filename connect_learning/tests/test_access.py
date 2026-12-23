# -*- coding: utf-8 -*-
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged

from .common import LearningCase


@tagged('post_install', '-at_install')
class TestAccess(LearningCase, TransactionCase):

    def test_reviewer_and_manager_boundaries(self):
        reviewer = self.user_with('learning-reviewer', 'connect_learning.group_learning_reviewer')
        manager = self.user_with('learning-manager', 'connect_learning.group_learning_manager')
        model = self.version()
        example = self.env['connect.learning.example'].create({
            'origin': 'synthetic', 'split': 'train', 'source_model': 'connect.recording',
            'source_id': 1, 'feature_version': '1', 'data': b'eA=='})
        self.env.invalidate_all()
        self.assertTrue(model.with_user(reviewer).name)
        with self.assertRaises(AccessError):
            model.with_user(reviewer).weights
        with self.assertRaises(AccessError):
            example.with_user(reviewer).read(['data'])
        with self.assertRaises(AccessError):
            model.with_user(reviewer).action_promote()
        with self.assertRaises(AccessError):
            model.with_user(reviewer).write({'state': 'promoted'})
        self.assertTrue(model.with_user(manager).weights)
        self.assertTrue(example.with_user(manager).data)

    def test_manager_cannot_bypass_the_gate(self):
        manager = self.user_with('learning-manager', 'connect_learning.group_learning_manager')
        model = self.version().with_user(manager)
        for values in ({'state': 'promoted'}, {'threshold': 0.01}, {'weights': b'eA=='},
                       {'checksum': 'x'}, {'metrics': {}}, {'hyperparameters': {'head': 'hinge'}}):
            with self.assertRaises(AccessError):
                model.write(values)
        Model = self.env['connect.learning.model'].with_user(manager)
        with self.assertRaises(AccessError):
            Model.create({'state': 'promoted'})
        with self.assertRaises(AccessError):
            Model.with_context(default_threshold=0.01).create({})
        draft = Model.create({})
        draft.write({'hyperparameters': {'epochs': 2}})
        self.assertEqual(draft.state, 'draft')

    def test_connect_admin_manages_learning(self):
        self.assertTrue(self.env.ref('connect.group_admin') in self.env.ref(
            'connect_learning.group_learning_manager').all_implied_by_ids)
