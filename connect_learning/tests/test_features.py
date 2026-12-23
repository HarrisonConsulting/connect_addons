# -*- coding: utf-8 -*-
import numpy as np

from odoo.tests import TransactionCase, tagged

from ..learning import features, store
from .common import card_number, card_words, tokens


@tagged('post_install', '-at_install')
class TestFeatures(TransactionCase):

    def test_two_card_numbers_give_the_same_arrays(self):
        first, second = card_number(1), card_number(2)
        self.assertNotEqual(first, second)
        made = [features.make_example(tokens(card_words(number))) for number in (first, second)]
        for name in ('ids', 'side', 'labels', 'rule'):
            np.testing.assert_array_equal(getattr(made[0], name), getattr(made[1], name))
        payload = store.dump_example(made[0])
        for number in (first, first[:8], first[-4:]):
            self.assertNotIn(number.encode(), payload)
            self.assertNotIn(number.encode(), b''.join(
                value.tobytes() for value in store.load(payload).values()))

    def test_no_vocabulary_entry_holds_a_number(self):
        for word in features.VOCAB:
            if not word.startswith('<') and word != 'cvv2':
                self.assertFalse(any(char.isdigit() for char in word), word)

    def test_spoken_and_numeric_numbers_have_the_same_length_shape(self):
        numeric = features.encode(tokens(['4111']))[0]
        spoken = features.encode(tokens(['four-one-one-one']))[0]
        self.assertEqual(features.VOCAB[numeric[0]], '<D4>')
        self.assertEqual(features.VOCAB[spoken[0]], '<S4>')

    def test_unknown_words_keep_only_length_and_case(self):
        ids = features.encode(tokens(['Xylophonist']))[0]
        self.assertEqual(features.VOCAB[ids[0]], '<W:10:title>')

    def test_placeholders_and_groups(self):
        ids = features.encode(tokens(['[card ending 1234]', '4111', '2222']))[0]
        self.assertEqual(
            [features.VOCAB[i] for i in ids], ['<CARD_ENDING>', '<GROUP4>', '<GROUP4>'])

    def test_luhn_bit_marks_a_valid_window(self):
        number = card_number(3)
        side = features.encode(tokens(card_words(number)))[1]
        self.assertTrue(side[4:8, 7].all())
        self.assertFalse(side[:4, 7].any())
