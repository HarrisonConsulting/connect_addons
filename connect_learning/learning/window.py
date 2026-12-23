# -*- coding: utf-8 -*-
"""Run a transcript a few timed segments at a time, overlapping.

A card number that crosses a segment boundary is whole in at least one window.
"""
import numpy as np

from odoo.addons.connect.models.card_guard import Hit

from . import features

MAX_SEGMENTS = 3
MAX_TOKENS = 256
CONTEXT = 16
BRIDGE = 2


def _segment_ranges(segments):
    ranges, start = [], 0
    for index in range(1, len(segments) + 1):
        if index == len(segments) or segments[index] != segments[index - 1]:
            while index - start > MAX_TOKENS:
                ranges.append((start, start + MAX_TOKENS))
                start += MAX_TOKENS - CONTEXT
            ranges.append((start, index))
            start = index
    return ranges


def windows(segments):
    """``(start, end)`` token ranges covering ``segments`` with overlap."""
    ranges = _segment_ranges(segments)
    result, first = [], 0
    while first < len(ranges):
        last = first
        while (last + 1 < len(ranges) and last + 1 - first < MAX_SEGMENTS
               and ranges[last + 1][1] - ranges[first][0] <= MAX_TOKENS):
            last += 1
        result.append((max(0, ranges[first][0] - CONTEXT),
                       min(len(segments), ranges[last][1] + CONTEXT)))
        if last == len(ranges) - 1:
            break
        first = max(first + 1, last)
    return result


def merge(size, spans, probabilities):
    """Highest card class probability of each token over every window."""
    merged = np.zeros((size, len(features.CLASSES) - 1), dtype=np.float32)
    for (start, end), probs in zip(spans, probabilities):
        merged[start:end] = np.maximum(merged[start:end], probs[:, 1:])
    return merged


def classify(card_probs, threshold, fillers=None):
    """Per-token class at ``threshold``, bridging short filler gaps."""
    size = len(card_probs)
    classes = np.zeros(size, dtype=np.int8)
    if not size:
        return classes
    best = card_probs.argmax(axis=1) + 1
    classes[card_probs.max(axis=1) >= threshold] = best[card_probs.max(axis=1) >= threshold]
    if fillers is None:
        return classes
    index = 0
    while index < size:
        if classes[index]:
            gap = index + 1
            while gap < size and not classes[gap] and fillers[gap] and gap - index <= BRIDGE:
                gap += 1
            if gap > index + 1 and gap < size and classes[gap] == classes[index]:
                classes[index + 1:gap] = classes[index]
            index = gap
        else:
            index += 1
    return classes


def hits(classes, card_probs):
    """Runs of one class as detector hits."""
    result, start = [], None
    for index in range(len(classes) + 1):
        current = classes[index] if index < len(classes) else 0
        if start is not None and current != classes[start]:
            peak = float(card_probs[start:index, classes[start] - 1].max())
            confidence = 'high' if peak >= 0.9 else 'medium' if peak >= 0.6 else 'low'
            result.append(Hit(features.CLASSES[classes[start]], start, index - 1, confidence))
            start = None
        if start is None and current:
            start = index
    return result
