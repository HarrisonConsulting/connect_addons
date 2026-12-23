# -*- coding: utf-8 -*-
"""Arrays on disk as npz, never pickle."""
import hashlib
import io

import numpy as np

from .features import Example

_EXAMPLE_FIELDS = ('ids', 'side', 'labels', 'rule', 'segments')


def dump(arrays):
    buffer = io.BytesIO()
    np.savez_compressed(buffer, **arrays)
    return buffer.getvalue()


def load(payload):
    with np.load(io.BytesIO(payload), allow_pickle=False) as data:
        return {name: data[name] for name in data.files}


def checksum(arrays):
    """Digest of the arrays themselves; npz bytes carry file times."""
    digest = hashlib.sha256()
    for name in sorted(arrays):
        value = arrays[name]
        digest.update(('%s:%s:%s' % (name, value.dtype.str, value.shape)).encode())
        digest.update(np.ascontiguousarray(value).tobytes())
    return digest.hexdigest()


def dump_example(example):
    return dump({name: getattr(example, name) for name in _EXAMPLE_FIELDS})


def load_example(payload):
    data = load(payload)
    return Example(*(data[name] for name in _EXAMPLE_FIELDS))
