# -*- coding: utf-8 -*-
"""Calls as a numeric matrix.

A row is a plain dict. A key that no row carries gives no column, so data a
database does not collect is absent from the matrix and never read as zero.
"""
import numpy as np

FEATURE_VERSION = '1'
DIRECTIONS = ('incoming', 'outgoing')
STATUSES = ('completed', 'busy', 'failed', 'no-answer', 'canceled')
CLIP = 3.0


def _one_hot(rows, key, values, prefix):
    names = ['%s_%s' % (prefix, value) for value in values]
    matrix = np.array([[row.get(key) == value for value in values] for row in rows], dtype=float)
    return names, matrix.reshape(len(rows), len(values))


def _cycle(rows, key, period, prefix):
    angle = 2 * np.pi * np.array([row[key] for row in rows], dtype=float) / period
    return ['%s_sin' % prefix, '%s_cos' % prefix], np.stack([np.sin(angle), np.cos(angle)], axis=1)


def _column(rows, key, name=None, log=False):
    values = np.array([row.get(key) or 0 for row in rows], dtype=float)
    if log:
        values = np.log1p(np.maximum(values, 0))
    return [name or key], values[:, None]


def build(rows):
    """``(column names, matrix)`` of ``rows``."""
    present = set().union(*rows) if rows else set()
    blocks = [
        _column(rows, 'duration', 'duration_log', log=True),
        _one_hot(rows, 'direction', DIRECTIONS, 'direction'),
        _one_hot(rows, 'status', STATUSES, 'status'),
        _cycle(rows, 'hour', 24, 'hour'),
        _cycle(rows, 'weekday', 7, 'weekday'),
        _column(rows, 'voicemail'),
        _column(rows, 'partner_known'),
        _column(rows, 'answered_by_agent'),
    ]
    for key, prefix in (('result', 'result'), ('voicemail_stage', 'stage'), ('queue', 'queue')):
        values = sorted({row[key] for row in rows if row.get(key)}) if key in present else []
        if values:
            blocks.append(_one_hot(rows, key, values, prefix))
    for key in ('has_ticket', 'has_lead', 'queued', 'abandoned'):
        if key in present:
            blocks.append(_column(rows, key))
    if 'wait' in present:
        blocks.append(_column(rows, 'wait', 'wait_log', log=True))
    names = [name for block_names, _values in blocks for name in block_names]
    return names, np.concatenate([values for _names, values in blocks], axis=1)


def standardise(matrix):
    """``(z, mean, std)``; a constant column is zero and rare values are clipped."""
    mean = matrix.mean(axis=0)
    std = matrix.std(axis=0)
    std = np.where(std > 1e-9, std, 1.0)
    return np.clip((matrix - mean) / std, -CLIP, CLIP), mean, std
