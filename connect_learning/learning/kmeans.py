# -*- coding: utf-8 -*-
"""Seeded k-means with the number of clusters chosen by silhouette."""
import numpy as np

SILHOUETTE_SAMPLE = 3000


def _squared(x, centroids):
    """Squared distance of every point to every centroid."""
    return np.maximum(
        (x * x).sum(axis=1)[:, None] - 2 * x @ centroids.T + (centroids * centroids).sum(axis=1), 0)


def _seed(x, k, rng):
    """k-means++: each new centre is drawn far from the ones already chosen."""
    chosen = [int(rng.integers(len(x)))]
    nearest = _squared(x, x[chosen])[:, 0]
    for _index in range(1, k):
        total = nearest.sum()
        pick = (int(rng.choice(len(x), p=nearest / total)) if total > 0
                else int(rng.integers(len(x))))
        chosen.append(pick)
        nearest = np.minimum(nearest, _squared(x, x[[pick]])[:, 0])
    return x[chosen].copy()


def _lloyd(x, centroids, iterations):
    k = len(centroids)
    labels = None
    for _index in range(iterations):
        distances = _squared(x, centroids)
        assigned = distances.argmin(axis=1)
        if labels is not None and np.array_equal(assigned, labels):
            break
        labels = assigned
        own = distances[np.arange(len(x)), labels]
        for cluster in range(k):
            members = labels == cluster
            if members.any():
                centroids[cluster] = x[members].mean(axis=0)
            else:
                # An empty cluster restarts at the point served worst.
                far = int(own.argmax())
                centroids[cluster] = x[far]
                own[far] = 0
    distances = _squared(x, centroids)
    labels = distances.argmin(axis=1)
    return labels, centroids, float(distances[np.arange(len(x)), labels].sum())


def fit(x, k, seed=1, n_init=5, iterations=100):
    """``(labels, centroids, inertia)`` of the best of ``n_init`` restarts."""
    x = np.asarray(x, dtype=np.float64)
    rng = np.random.default_rng(seed)
    best = None
    for _index in range(n_init):
        result = _lloyd(x, _seed(x, k, rng), iterations)
        if best is None or result[2] < best[2]:
            best = result
    return best


def silhouette(x, labels, seed=1, sample=SILHOUETTE_SAMPLE):
    """Mean silhouette over a seeded sample of at most ``sample`` points."""
    x = np.asarray(x, dtype=np.float64)
    labels = np.asarray(labels)
    if len(x) > sample:
        keep = np.sort(np.random.default_rng(seed).choice(len(x), sample, replace=False))
        x, labels = x[keep], labels[keep]
    present = np.unique(labels)
    if len(present) < 2:
        return 0.0
    distances = np.sqrt(_squared(x, x))
    np.fill_diagonal(distances, 0)
    totals = np.stack([distances[:, labels == cluster].sum(axis=1) for cluster in present], axis=1)
    sizes = np.array([(labels == cluster).sum() for cluster in present])
    own = np.searchsorted(present, labels)
    rows = np.arange(len(x))
    inside = totals[rows, own] / np.maximum(sizes[own] - 1, 1)
    others = totals / sizes
    others[rows, own] = np.inf
    nearest = others.min(axis=1)
    scale = np.maximum(inside, nearest)
    scores = np.where((sizes[own] > 1) & (scale > 0),
                      (nearest - inside) / np.where(scale > 0, scale, 1), 0.0)
    return float(scores.mean())


def choose(x, k_max=12, seed=1, n_init=5):
    """``(k, labels, centroids, {k: silhouette})`` for the best ``k`` from 2 up."""
    x = np.asarray(x, dtype=np.float64)
    limit = min(k_max, len(np.unique(x, axis=0)), len(x) - 1)
    if limit < 2:
        raise ValueError('not enough distinct points to cluster')
    scores, best = {}, None
    for k in range(2, limit + 1):
        labels, centroids, _inertia = fit(x, k, seed, n_init)
        scores[k] = silhouette(x, labels, seed)
        if best is None or scores[k] > scores[best[0]]:
            best = (k, labels, centroids)
    return best[0], best[1], best[2], scores
