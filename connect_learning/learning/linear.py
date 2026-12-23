# -*- coding: utf-8 -*-
"""One-vs-rest hinge over the one-hot features of a token and its neighbours."""
import numpy as np

from . import features
from .cnn import CLASS_COUNT, Network, one_hot_side

REACH = 6


class Linear(Network):

    kind = 'card_linear'

    @classmethod
    def create(cls, rng, vocab=len(features.VOCAB), head='hinge', dtype=np.float32):
        width = 2 * REACH + 1
        return cls({
            'word': np.zeros((width, vocab, CLASS_COUNT), dtype=dtype),
            'side': np.zeros((width, features.SIDE_WIDTH, CLASS_COUNT), dtype=dtype),
            'bias': np.zeros(CLASS_COUNT, dtype=dtype),
        }, head)

    def logits(self, ids, side, mask):
        p = self.params
        size = ids.shape[1]
        side_hot = one_hot_side(side, p['side'].dtype) * mask[..., None]
        out = np.zeros(ids.shape + (CLASS_COUNT,), dtype=p['bias'].dtype) + p['bias']
        for number, offset in enumerate(range(-REACH, REACH + 1)):
            source = slice(max(0, offset), min(size, size + offset))
            target = slice(max(0, -offset), min(size, size - offset))
            if source.start >= source.stop:
                continue
            out[:, target] += (p['word'][number][ids[:, source]] * mask[:, source, None]
                               + side_hot[:, source] @ p['side'][number])
        return out, side_hot

    def loss_and_grads(self, ids, side, labels, mask, weights):
        logits, side_hot = self.logits(ids, side, mask)
        total = weights.sum() or 1.0
        target = -np.ones(logits.shape, dtype=logits.dtype)
        np.put_along_axis(target, labels[..., None], 1, axis=-1)
        margin = 1 - target * logits
        loss = float((np.maximum(margin, 0).sum(axis=-1) * weights).sum() / total)
        delta = -(target * (margin > 0)) * (weights / total)[..., None].astype(logits.dtype)
        grads = {name: np.zeros_like(value) for name, value in self.params.items()}
        grads['bias'] = delta.sum(axis=(0, 1))
        size = ids.shape[1]
        for number, offset in enumerate(range(-REACH, REACH + 1)):
            source = slice(max(0, offset), min(size, size + offset))
            goal = slice(max(0, -offset), min(size, size - offset))
            if source.start >= source.stop:
                continue
            part = delta[:, goal]
            np.add.at(grads['word'][number], ids[:, source],
                      part * mask[:, source, None])
            grads['side'][number] = (
                side_hot[:, source].reshape(-1, features.SIDE_WIDTH).T
                @ part.reshape(-1, CLASS_COUNT))
        return loss, grads


def network(kind, params, head):
    """The model of ``kind`` around stored ``params``."""
    from .cnn import CNN
    return {'card_cnn': CNN, 'card_linear': Linear}[kind](params, head)
