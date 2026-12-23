# -*- coding: utf-8 -*-
import numpy as np

from odoo.tests import TransactionCase, tagged

from ..learning import cnn, features, linear, store, synth


@tagged('post_install', '-at_install')
class TestCnn(TransactionCase):

    def _batch(self, rng):
        ids = rng.integers(0, len(features.VOCAB), (2, 9))
        side = np.stack([rng.integers(0, size, (2, 9)) for size in features.SIDE_SIZES], axis=-1)
        labels = rng.integers(0, cnn.CLASS_COUNT, (2, 9))
        mask = np.ones((2, 9), dtype=np.float64)
        mask[1, 7:] = 0
        return ids, side.astype(np.int8), labels, mask, mask * np.where(labels > 0, 4.0, 1.0)

    def _check(self, network, batch):
        _loss, grads = network.loss_and_grads(*batch)
        step = 1e-6
        for name, value in network.params.items():
            # The entries that carry gradient, so the check is not of zeros.
            busy = np.argsort(np.abs(grads[name]).ravel())[-4:]
            for flat in busy:
                index = np.unravel_index(flat, value.shape)
                held = value[index]
                value[index] = held + step
                up = network.loss_and_grads(*batch)[0]
                value[index] = held - step
                down = network.loss_and_grads(*batch)[0]
                value[index] = held
                self.assertAlmostEqual(
                    (up - down) / (2 * step), grads[name][index], delta=1e-5, msg=name)

    def test_cnn_gradients(self):
        for head in ('softmax', 'hinge'):
            rng = np.random.default_rng(1)
            network = cnn.CNN.create(rng, embed=3, filters=4, head=head, dtype=np.float64)
            # Off the kinks: zero biases tie the classes where a filter is silent.
            for value in network.params.values():
                value += rng.standard_normal(value.shape) * 0.05
            self._check(network, self._batch(rng))

    def test_linear_gradients(self):
        rng = np.random.default_rng(2)
        network = linear.Linear.create(rng, dtype=np.float64)
        for value in network.params.values():
            value += rng.standard_normal(value.shape) * 0.05
        self._check(network, self._batch(rng))

    def test_same_seed_gives_the_same_weights(self):
        train, valid = synth.examples(40, 5), synth.examples(10, 6)

        def run():
            rng = np.random.default_rng(3)
            network = cnn.CNN.create(rng)
            cnn.fit(network, train, valid, {'epochs': 2}, rng)
            return store.checksum(network.params)

        self.assertEqual(run(), run())

    def test_store_round_trip_without_pickle(self):
        network = cnn.CNN.create(np.random.default_rng(4))
        loaded = store.load(store.dump(network.params))
        self.assertEqual(store.checksum(loaded), store.checksum(network.params))
