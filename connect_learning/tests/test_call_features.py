# -*- coding: utf-8 -*-
import numpy as np

from odoo.tests import TransactionCase, tagged

from ..learning import call_features, topics
from .common import card_number

ROW = {'duration': 30, 'direction': 'incoming', 'status': 'completed', 'hour': 9, 'weekday': 0,
       'voicemail': False, 'partner_known': True, 'answered_by_agent': True, 'answered': True}


@tagged('post_install', '-at_install')
class TestCallFeatures(TransactionCase):

    def test_absent_data_gives_no_columns(self):
        rows = [ROW, dict(ROW, duration=200, direction='outgoing')]
        names, matrix = call_features.build(rows)
        self.assertEqual(matrix.shape, (2, len(names)))
        self.assertFalse({'queued', 'wait_log', 'has_ticket', 'has_lead'} & set(names))
        extra = [dict(row, queued=True, wait=12, has_ticket=False, result='missed') for row in rows]
        more, wider = call_features.build(extra)
        self.assertEqual([name for name in more if name in names], names)
        self.assertEqual(
            set(more) - set(names), {'queued', 'wait_log', 'has_ticket', 'result_missed'})
        np.testing.assert_array_equal(wider[:, [more.index(name) for name in names]], matrix)

    def test_constant_columns_are_zero(self):
        _names, matrix = call_features.build([ROW, ROW])
        self.assertFalse(call_features.standardise(matrix)[0].any())

    def test_top_terms_hold_no_numbers(self):
        number = card_number(4)
        text = ('00:00:03 my invoice %s %s [card number removed] four two nine '
                'invoice1234 someone@example.com refund') % (number, number[:4])
        words = topics.terms(text)
        self.assertEqual(words, ['invoice', 'refund'])
        documents = [words] * 3 + [['delivery']] * 3
        found = topics.top_terms(documents, [0, 0, 0, 1, 1, 1], 0)
        self.assertEqual(found, ['invoice', 'refund'])

    def test_a_word_said_by_one_caller_names_nothing(self):
        documents = [['zelda', 'refund'], ['refund'], ['refund'], ['delivery']]
        self.assertEqual(topics.top_terms(documents, [0, 0, 0, 1], 0), ['refund'])

    def test_embedding(self):
        documents = [['refund', 'invoice']] * 4 + [['delivery', 'parcel']] * 4
        matrix = topics.embed(documents)
        self.assertEqual(len(matrix), 8)
        self.assertLessEqual(matrix.shape[1], topics.DIMENSIONS)
        np.testing.assert_array_equal(matrix, topics.embed(documents))
        self.assertEqual(topics.embed([[], []]).shape, (2, 0))
