# -*- coding: utf-8 -*-
from unittest.mock import patch

from psycopg2 import IntegrityError

from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger

from .common import LearningCase

KINDS = ('pan', 'pan_partial', 'cvc', 'expiry')


def _scores(recall, precision=0.99, spans=400):
    return {'recall': recall, 'precision': precision, 'f1': recall, 'spans': spans,
            'kinds': {kind: {'recall': recall, 'spans': spans // 4} for kind in KINDS}}


@tagged('post_install', '-at_install')
class TestPromotion(LearningCase, TransactionCase):

    def _gate(self, model, scores):
        """Put ``model`` in use with measured scores per version id."""
        cls = type(self.env['connect.learning.model'])
        with patch.object(cls, '_test_set', lambda _self: []), \
                patch.object(cls, '_measure', lambda this, _examples: scores[this.id]):
            return model._promote()

    def _result(self, model, rule=0.9, union_precision=0.98, spans=400):
        return {'model': _scores(model, spans=spans), 'rule': _scores(rule, spans=spans),
                'union': _scores(max(model, rule), union_precision, spans)}

    def test_gate_refuses_and_says_why(self):
        for result in (self._result(0.8), self._result(0.95, spans=8),
                       self._result(0.95, union_precision=0.5)):
            model = self.version()
            self.assertFalse(self._gate(model, {model.id: result}))
            self.assertEqual(model.state, 'trained')
            self.assertTrue(model.metrics['gate']['refused'])
            self.assertTrue(model.promotion_note)
            self.assertIn('Not put in use', model.message_ids[0].body)

    def test_gate_refuses_a_regression_against_the_version_in_use(self):
        first = self.version()
        self.assertTrue(self._gate(first, {first.id: self._result(0.98)}))
        second = self.version()
        self.assertFalse(self._gate(
            second, {second.id: self._result(0.95), first.id: self._result(0.98)}))
        self.assertEqual(first.state, 'promoted')

    def test_passing_version_replaces_the_one_in_use_and_can_be_reverted(self):
        first, second = self.version(), self.version()
        self.assertTrue(self._gate(first, {first.id: self._result(0.95)}))
        self.assertTrue(self._gate(
            second, {second.id: self._result(0.96), first.id: self._result(0.95)}))
        self.assertEqual((first.state, second.state), ('retired', 'promoted'))
        self.assertTrue(second.promoted_at and second.promoted_by)
        second.action_revert_to_previous()
        self.assertEqual((first.state, second.state), ('promoted', 'retired'))

    def test_one_version_in_use_per_kind_and_company(self):
        self.version(promoted=True)
        other = self.version()
        with self.assertRaises(IntegrityError), mute_logger('odoo.sql_db'), self.env.cr.savepoint():
            other.state = 'promoted'
            self.env.flush_all()
