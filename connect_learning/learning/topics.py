# -*- coding: utf-8 -*-
"""What calls are about: hashed TF-IDF over masked text, reduced by SVD.

Only plain words are read. Digits, spoken numbers and masking labels are
dropped, so no term can carry part of a number.
"""
import re
import zlib
from collections import Counter

import numpy as np

from odoo.addons.connect.models import card_guard

BUCKETS = 512
DIMENSIONS = 16
# A term is named for a group only when this many of its calls say it, so
# that one caller's name never labels a cluster.
MIN_CALLS = 3

_WORD_RE = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)*")
_TIMESTAMP_RE = re.compile(r'\b\d{1,2}:\d{2}(?::\d{2})?\b')
STOP_WORDS = frozenset('''
a about above after again against ago all almost already also alright am an and
another any anyone anything are around as ask at away back be because been
before being below best better between big both but by bye call called caller
calling came can can't cannot come coming could couldn't day did didn't do does
doesn't doing don't done down during each either else end enough even ever every
everything few find fine first for from further get gets getting give go goes
going gonna good got great had has hasn't have haven't having he hear heard
hello help her here hers hey hi him his hold hope how however i i'd i'll i'm
i've if in information into is isn't it it's its just keep kind know last let
let's like little long look looking lot made make many may maybe me mean might
mine more most much must my myself name need needs never new next nice no nobody
none nor not nothing now number of off oh ok okay on once one only or other our
ours out over own people perfect perhaps person phone please put question quick
quite rather really reason right said same say saying says see seem seen send
sent shall she should shouldn't show since sir so some someone something soon
sorry sound speak speaking still such sure take taking talk tell than thank
thanks that that's the their theirs them then there there's these they thing
things think this those though through time to today together told tomorrow too
took try trying two uh um under until up upon us use used very via wait want
wanted was wasn't way we we'll we're we've week welcome well went were what
what's when where whether which while who whom whose why will with within without
won't work would wouldn't yeah yep yes yet you you'd you'll you're you've your
yours yourself
ah er hmm mhm uhm yup nope gotcha
oh zero nought three four five six seven eight nine ten eleven twelve thirteen
fourteen fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty
sixty seventy eighty ninety hundred thousand million double triple
'''.split())


def terms(text):
    """The content words of one call's stored text."""
    text = card_guard._TOKEN_RE.sub(
        lambda match: ' ' if match.group('label') else match.group(), text or '')
    text = _TIMESTAMP_RE.sub(' ', text).lower().replace('’', "'")
    words = []
    for chunk in text.split():
        # A chunk with a digit or an address sign is dropped whole.
        if '@' in chunk or any(char.isdigit() for char in chunk):
            continue
        words.extend(word for word in _WORD_RE.findall(chunk)
                     if len(word) > 2 and word not in STOP_WORDS)
    return words


def embed(documents, dimensions=DIMENSIONS, buckets=BUCKETS):
    """One row per document of term lists; no columns when nothing was said."""
    counts = np.zeros((len(documents), buckets), dtype=np.float32)
    for row, words in enumerate(documents):
        for word, count in Counter(words).items():
            counts[row, zlib.crc32(word.encode()) % buckets] += count
    said = (counts > 0).sum(axis=0)
    if not said.any():
        return np.zeros((len(documents), 0))
    weighted = np.log1p(counts) * (np.log((1 + len(documents)) / (1 + said)) + 1).astype(np.float32)
    norms = np.linalg.norm(weighted, axis=1, keepdims=True)
    weighted /= np.where(norms > 0, norms, 1)
    u, s, vt = np.linalg.svd(weighted, full_matrices=False)
    size = min(dimensions, int((s > s[0] * 1e-6).sum()))
    # A singular vector's sign is arbitrary; fix it so a run repeats.
    signs = np.sign(vt[np.arange(size), np.abs(vt[:size]).argmax(axis=1)])
    return (u[:, :size] * s[:size] * signs).astype(np.float64)


def top_terms(documents, labels, cluster, limit=10, minimum=MIN_CALLS):
    """Words said in more of this cluster's calls than of all calls."""
    everywhere = Counter(word for words in documents for word in set(words))
    inside = [set(words) for words, label in zip(documents, labels) if label == cluster]
    counts = Counter(word for words in inside for word in words)
    lift = {
        word: count / len(inside) - everywhere[word] / len(documents)
        for word, count in counts.items() if count >= minimum}
    ranked = sorted((word for word in lift if lift[word] > 0), key=lambda word: (-lift[word], word))
    return ranked[:limit]
