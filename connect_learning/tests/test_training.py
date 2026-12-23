# -*- coding: utf-8 -*-
import numpy as np

from odoo.tests import TransactionCase, tagged

from ..learning import cnn, linear, metrics, synth, window


@tagged('post_install', '-at_install')
class TestTraining(TransactionCase):

    def _score(self, network, train, valid, test, hyper, rng):
        cnn.fit(network, train, valid, hyper, rng)
        return metrics.score(
            test, [window.classify(network.probs(example), 0.3) for example in test])

    def test_networks_learn_card_data_from_synthetic_calls(self):
        train, valid = synth.examples(600, 11), synth.examples(150, 12)
        test = synth.examples(300, 13)
        rng = np.random.default_rng(1)
        convolved = self._score(cnn.CNN.create(rng), train, valid, test, {'epochs': 8}, rng)
        self.assertGreaterEqual(convolved['recall'], 0.95)
        self.assertGreaterEqual(convolved['precision'], 0.9)
        rng = np.random.default_rng(1)
        baseline = self._score(
            linear.Linear.create(rng), train, valid, test,
            {'epochs': 6, 'lr': 0.03, 'decay': 1e-5}, rng)
        self.assertGreaterEqual(baseline['recall'], 0.9)
        self.assertGreaterEqual(baseline['precision'], 0.9)

    def test_train_action_stores_a_version_with_metrics(self):
        model = self.env['connect.learning.model']._create_version(
            'card_cnn', {'synthetic': 300, 'valid': 100, 'test': 150, 'epochs': 4})
        model._train()
        self.assertEqual(model.state, 'trained')
        self.assertTrue(model.weights and model.checksum and model.dataset_hash)
        self.assertEqual(model.data_scope, 'synthetic')
        self.assertIn('test', model.metrics)
