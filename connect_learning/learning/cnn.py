# -*- coding: utf-8 -*-
"""A windowed one dimensional CNN that labels each token, in numpy.

Embedding and side channels, a width five convolution, a second one dilated by
two, and five classes per token. ``fit`` also trains the linear baseline.
"""
import numpy as np

from . import features, metrics, window
from .adam import Adam

EMBED = 24
FILTERS = 48
FIRST_OFFSETS = (-2, -1, 0, 1, 2)
SECOND_OFFSETS = (-4, -2, 0, 2, 4)
CLASS_COUNT = len(features.CLASSES)

DEFAULTS = {
    'head': 'softmax', 'lr': 3e-3, 'decay': 1e-4, 'epochs': 12, 'batch': 24,
    'card_weight': 4.0, 'patience': 4,
}


def shift_stack(x, offsets):
    """``x[:, t + o]`` for every offset, zero past the ends."""
    batch, size, width = x.shape
    out = np.zeros((batch, size, width * len(offsets)), dtype=x.dtype)
    for number, offset in enumerate(offsets):
        block = out[:, :, number * width:(number + 1) * width]
        if offset >= 0:
            block[:, :size - offset] = x[:, offset:]
        else:
            block[:, -offset:] = x[:, :size + offset]
    return out


def shift_back(grad, offsets, width):
    """The gradient of ``shift_stack`` with respect to its input."""
    batch, size, _ = grad.shape
    out = np.zeros((batch, size, width), dtype=grad.dtype)
    for number, offset in enumerate(offsets):
        block = grad[:, :, number * width:(number + 1) * width]
        if offset >= 0:
            out[:, offset:] += block[:, :size - offset]
        else:
            out[:, :size + offset] += block[:, -offset:]
    return out


def one_hot_side(side, dtype=np.float32):
    out = np.zeros(side.shape[:-1] + (features.SIDE_WIDTH,), dtype=dtype)
    offset = 0
    for column, size in enumerate(features.SIDE_SIZES):
        np.put_along_axis(out, (side[..., column:column + 1] + offset).astype(np.intp), 1, axis=-1)
        offset += size
    return out


def softmax(logits):
    shifted = np.exp(logits - logits.max(axis=-1, keepdims=True))
    return shifted / shifted.sum(axis=-1, keepdims=True)


def loss_and_grad(logits, labels, weights, head):
    """Mean weighted loss and its gradient at ``logits``."""
    total = weights.sum() or 1.0
    correct = np.take_along_axis(logits, labels[..., None], axis=-1)
    if head == 'hinge':
        margins = 1 + logits - correct
        np.put_along_axis(margins, labels[..., None], 0, axis=-1)
        worst = margins.argmax(axis=-1)[..., None]
        value = np.maximum(0, np.take_along_axis(margins, worst, axis=-1))
        loss = float((value[..., 0] * weights).sum() / total)
        grad = np.zeros_like(logits)
        active = (value > 0).astype(logits.dtype)
        np.put_along_axis(grad, worst, active, axis=-1)
        np.put_along_axis(
            grad, labels[..., None],
            np.take_along_axis(grad, labels[..., None], axis=-1) - active, axis=-1)
    else:
        probs = softmax(logits)
        picked = np.take_along_axis(probs, labels[..., None], axis=-1)[..., 0]
        loss = float(-(np.log(picked + 1e-12) * weights).sum() / total)
        grad = probs
        np.put_along_axis(
            grad, labels[..., None],
            np.take_along_axis(grad, labels[..., None], axis=-1) - 1, axis=-1)
    return loss, grad * (weights / total)[..., None].astype(logits.dtype)


def batch_of(pieces, card_weight):
    """``(ids, side, labels, mask, weights)`` of ``(example, start, end)`` pieces."""
    size = max(end - start for _example, start, end in pieces)
    ids = np.zeros((len(pieces), size), dtype=np.intp)
    side = np.zeros((len(pieces), size, len(features.SIDE_SIZES)), dtype=np.int8)
    labels = np.zeros((len(pieces), size), dtype=np.intp)
    mask = np.zeros((len(pieces), size), dtype=np.float32)
    for row, (example, start, end) in enumerate(pieces):
        length = end - start
        ids[row, :length] = example.ids[start:end]
        side[row, :length] = example.side[start:end]
        labels[row, :length] = example.labels[start:end]
        mask[row, :length] = 1
    weights = mask * np.where(labels > 0, card_weight, 1.0).astype(np.float32)
    return ids, side, labels, mask, weights


class Network:
    """What training and inference need from a model."""

    kind = None

    def __init__(self, params, head='softmax'):
        self.params = params
        self.head = head

    def probs(self, example):
        """Highest card class probabilities of each token of ``example``."""
        spans = window.windows(example.segments)
        if not spans:
            return window.merge(0, [], [])
        outputs = []
        for start, end in spans:
            ids, side, _labels, mask, _weights = batch_of([(example, start, end)], 1.0)
            outputs.append(softmax(self.logits(ids, side, mask)[0])[0])
        return window.merge(len(example), spans, outputs)


class CNN(Network):

    kind = 'card_cnn'

    @classmethod
    def create(cls, rng, vocab=len(features.VOCAB), embed=EMBED, filters=FILTERS,
               head='softmax', dtype=np.float32):
        def weights(rows, cols):
            return (rng.standard_normal((rows, cols)) * np.sqrt(2.0 / rows)).astype(dtype)

        width = embed + features.SIDE_WIDTH
        return cls({
            'embed': (rng.standard_normal((vocab, embed)) * 0.1).astype(dtype),
            'w1': weights(width * len(FIRST_OFFSETS), filters),
            'b1': np.zeros(filters, dtype=dtype),
            'w2': weights(filters * len(SECOND_OFFSETS), filters),
            'b2': np.zeros(filters, dtype=dtype),
            'wo': weights(filters, CLASS_COUNT) * 0.5,
            'bo': np.zeros(CLASS_COUNT, dtype=dtype),
        }, head)

    def logits(self, ids, side, mask):
        p = self.params
        mask = mask[..., None].astype(p['embed'].dtype)
        x = np.concatenate(
            [p['embed'][ids], one_hot_side(side, p['embed'].dtype)], axis=-1) * mask
        x1 = shift_stack(x, FIRST_OFFSETS)
        h1 = np.maximum(x1 @ p['w1'] + p['b1'], 0) * mask
        x2 = shift_stack(h1, SECOND_OFFSETS)
        h2 = np.maximum(x2 @ p['w2'] + p['b2'], 0) * mask
        return h2 @ p['wo'] + p['bo'], (ids, x, x1, h1, x2, h2)

    def loss_and_grads(self, ids, side, labels, mask, weights):
        p = self.params
        logits, (ids, x, x1, h1, x2, h2) = self.logits(ids, side, mask)
        loss, d_logits = loss_and_grad(logits, labels, weights, self.head)

        def dense(inputs, delta):
            return inputs.reshape(-1, inputs.shape[-1]).T @ delta.reshape(-1, delta.shape[-1])

        grads = {'wo': dense(h2, d_logits), 'bo': d_logits.sum(axis=(0, 1))}
        d_h2 = (d_logits @ p['wo'].T) * (h2 > 0)
        grads['w2'], grads['b2'] = dense(x2, d_h2), d_h2.sum(axis=(0, 1))
        d_h1 = shift_back(d_h2 @ p['w2'].T, SECOND_OFFSETS, h1.shape[-1]) * (h1 > 0)
        grads['w1'], grads['b1'] = dense(x1, d_h1), d_h1.sum(axis=(0, 1))
        d_x = shift_back(d_h1 @ p['w1'].T, FIRST_OFFSETS, x.shape[-1])
        d_x = d_x * mask[..., None]
        grads['embed'] = np.zeros_like(p['embed'])
        np.add.at(grads['embed'], ids, d_x[..., :p['embed'].shape[1]].astype(p['embed'].dtype))
        return loss, grads


def fit(model, train, valid, hyper, rng):
    """Train ``model`` with Adam, keeping the epoch that finds the most on ``valid``."""
    hyper = dict(DEFAULTS, **(hyper or {}))
    pieces = [(example, start, end) for example in train
              for start, end in window.windows(example.segments)]
    optimizer = Adam(model.params, lr=hyper['lr'], decay=hyper['decay'])
    best, best_params, waited, history = None, None, 0, []
    for _epoch in range(hyper['epochs']):
        order = rng.permutation(len(pieces))
        # Batches of similar length waste less on padding.
        order = sorted(order, key=lambda i: pieces[i][2] - pieces[i][1])
        batches = [order[i:i + hyper['batch']] for i in range(0, len(order), hyper['batch'])]
        losses = []
        for number in rng.permutation(len(batches)):
            batch = batch_of([pieces[i] for i in batches[number]], hyper['card_weight'])
            loss, grads = model.loss_and_grads(*batch)
            optimizer.step(model.params, grads)
            losses.append(loss)
        result = metrics.score(valid, [
            window.classify(model.probs(example), 0.5) for example in valid])
        history.append({'loss': float(np.mean(losses)), 'recall': result['recall'],
                        'precision': result['precision']})
        key = (round(result['recall'], 4), round(result['precision'], 4))
        if best is None or key > best:
            best, waited = key, 0
            best_params = {name: value.copy() for name, value in model.params.items()}
        else:
            waited += 1
            if waited >= hyper['patience']:
                break
    if best_params is not None:
        model.params = best_params
    return history
