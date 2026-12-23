# -*- coding: utf-8 -*-
import numpy as np

from odoo.tests import TransactionCase, tagged

from ..learning import kmeans


def blobs(count=3, size=60, seed=3):
    rng = np.random.default_rng(seed)
    centres = np.array([[0, 0], [10, 0], [0, 10], [10, 10]])[:count]
    points = np.concatenate([centre + rng.normal(0, 0.5, (size, 2)) for centre in centres])
    return points, np.repeat(np.arange(count), size)


@tagged('post_install', '-at_install')
class TestKMeans(TransactionCase):

    def test_recovers_blobs_and_picks_their_number(self):
        points, truth = blobs()
        k, labels, centroids, scores = kmeans.choose(points, k_max=6, seed=5)
        self.assertEqual(k, 3)
        self.assertEqual(len(centroids), 3)
        self.assertEqual(len({(t, found) for t, found in zip(truth.tolist(), labels.tolist())}), 3)
        self.assertGreater(scores[3], 0.8)

    def test_the_same_seed_repeats(self):
        points, _truth = blobs(4)
        first = kmeans.choose(points, k_max=6, seed=2)
        second = kmeans.choose(points, k_max=6, seed=2)
        np.testing.assert_array_equal(first[1], second[1])
        np.testing.assert_array_equal(first[2], second[2])

    def test_silhouette_samples_large_sets(self):
        points, truth = blobs(size=200)
        self.assertGreater(kmeans.silhouette(points, truth, sample=100), 0.8)

    def test_identical_points_are_refused(self):
        with self.assertRaises(ValueError):
            kmeans.choose(np.ones((20, 3)))
