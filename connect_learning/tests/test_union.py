# -*- coding: utf-8 -*-
import random
from unittest.mock import patch

import numpy as np

from odoo.tests import TransactionCase, tagged

from odoo.addons.connect.models import card_guard

from ..learning import cnn
from .common import LearningCase, card_number, card_words, tokens


@tagged('post_install', '-at_install')
class TestUnion(LearningCase, TransactionCase):

    def test_random_classifier_output_never_narrows_a_rule_finding(self):
        self.version(promoted=True, threshold=0.5)
        words = card_words(card_number(1)) + ['security', 'code', 'is', '123', 'banana']
        rules = card_guard.scan(tokens(words))
        text = ' '.join(words)
        floor = card_guard.mask_text(text)[0]
        detector = self.env['connect.card.detector']
        for seed in range(30):
            rng = np.random.default_rng(seed)

            def noise(_network, example, rng=rng):
                return rng.random((len(example), 4)).astype(np.float32)

            with patch.object(cnn.CNN, 'probs', noise):
                extra = detector._extra_detectors()
                hits = card_guard.scan(tokens(words), extra)
                masked = card_guard.mask_text(text, extra)[0]
            for rule in rules:
                self.assertTrue(any(
                    hit.kind == rule.kind and hit.first <= rule.first and hit.last >= rule.last
                    and hit.last4 == rule.last4 for hit in hits), seed)
            for label in card_guard._TOKEN_RE.finditer(floor):
                if label.group('label'):
                    self.assertIn(label.group(), masked, seed)
            survivors = {word for word in masked.split()}
            self.assertTrue(survivors.isdisjoint(card_words(card_number(1))[4:8]), seed)

    def test_classifier_failure_keeps_the_rules_and_flags_the_record(self):
        self.version(promoted=True)
        number = card_number(random.random())

        def boom(*_args):
            raise ValueError('text that must not be logged')

        with patch.object(cnn.CNN, 'probs', boom), \
                self.assertLogs('odoo.addons.connect_learning', level='WARNING') as logs:
            record = self.recording(transcript=' '.join(card_words(number)))
        self.assertIn('[card ending', record.transcript)
        self.assertEqual(record.learning_state, 'error')
        self.assertNotIn('must not be logged', ''.join(logs.output))

    def test_detector_version_names_the_version_in_use(self):
        detector = self.env['connect.card.detector']
        base = detector._detector_version()
        model = self.version(promoted=True)
        self.assertEqual(detector._detector_version(), '%s+%s' % (base, model.name))
        self.params.set_param('connect_learning.card_model', 'False')
        self.assertEqual(detector._detector_version(), base)
        self.assertEqual(detector._extra_detectors(), [])
