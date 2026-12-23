# -*- coding: utf-8 -*-
"""Redaction metrics.

A labelled span counts as found only when every one of its tokens is covered,
by any card class: a half masked number is a leak. Precision is per token, as
every token wrongly removed is gone for good.
"""
import numpy as np

from .features import CLASSES


def spans(classes):
    """``(class, start, end)`` of each run of one non-zero class."""
    result, start = [], None
    for index in range(len(classes) + 1):
        current = classes[index] if index < len(classes) else 0
        if start is not None and current != classes[start]:
            result.append((int(classes[start]), start, index))
            start = None
        if start is None and current:
            start = index
    return result


def score(examples, predictions):
    """Recall per kind and overall, token precision and their harmonic mean."""
    found = {kind: 0 for kind in CLASSES[1:]}
    total = {kind: 0 for kind in CLASSES[1:]}
    right = flagged = 0
    for example, predicted in zip(examples, predictions):
        for kind, start, end in spans(example.labels):
            total[CLASSES[kind]] += 1
            found[CLASSES[kind]] += bool(np.all(predicted[start:end]))
        flagged += int(np.count_nonzero(predicted))
        right += int(np.count_nonzero((predicted > 0) & (example.labels > 0)))
    count = sum(total.values())
    recall = sum(found.values()) / count if count else 1.0
    precision = right / flagged if flagged else 1.0
    return {
        'recall': recall,
        'precision': precision,
        'f1': 2 * recall * precision / (recall + precision) if recall + precision else 0.0,
        'spans': count,
        'kinds': {
            kind: {'recall': found[kind] / total[kind] if total[kind] else 1.0,
                   'spans': total[kind]}
            for kind in CLASSES[1:]},
    }


def union(rule, predicted):
    """What the rules and the model flag together."""
    return np.where(rule > 0, rule, predicted)


def recall_at_least(candidate, floor):
    """True when ``candidate`` finds no smaller share of any kind than ``floor``."""
    return all(
        candidate['kinds'][kind]['recall'] >= value['recall'] - 1e-9
        for kind, value in floor['kinds'].items() if value['spans'])
