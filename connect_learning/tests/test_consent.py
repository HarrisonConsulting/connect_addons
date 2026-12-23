# -*- coding: utf-8 -*-
from types import SimpleNamespace

from odoo.tests import TransactionCase, tagged

from .common import LearningCase, card_number, card_words


@tagged('post_install', '-at_install')
class TestConsent(LearningCase, TransactionCase):

    def _transcribed(self):
        words = card_words(card_number(5))
        record = self.recording()
        record._guard_transcript(SimpleNamespace(
            words=[SimpleNamespace(word=word, start=1.0 + i, end=1.8 + i)
                   for i, word in enumerate(words)],
            segments=[SimpleNamespace(text=' '.join(words), start=1.0, end=12.0)],
            duration=12.0, text=' '.join(words)))
        return self.env['connect.learning.example'].search(
            [('source_model', '=', record._name), ('source_id', '=', record.id)])

    def _settings(self, consent):
        self.env['res.config.settings'].create(
            {'connect_learning_train_on_own_data': consent}).set_values()

    def test_nothing_is_captured_without_consent(self):
        self.assertFalse(self._transcribed())

    def test_capture_labels_come_from_the_rules(self):
        self._settings(True)
        example = self._transcribed()
        self.assertEqual(example.origin, 'rule')
        loaded = example._load()[0]
        self.assertEqual(loaded.labels.tolist(), loaded.rule.tolist())
        self.assertTrue(loaded.labels.any())

    def test_turning_consent_off_stops_own_data_training(self):
        self._settings(True)
        example = self._transcribed()
        model = self.env['connect.learning.model']._create_version(
            'card_cnn', {'synthetic': 20, 'valid': 10})
        example.split = 'train'
        self.assertTrue(model._training_data()[2]['own'])
        self._settings(False)
        self.assertFalse(example.active)
        self.assertEqual(model._training_data()[2]['own'], 0)

    def test_purge_deletes_own_examples(self):
        self._settings(True)
        example = self._transcribed()
        self._settings(False)
        self.env['res.config.settings'].create({}).action_connect_learning_purge()
        self.assertFalse(example.exists())
