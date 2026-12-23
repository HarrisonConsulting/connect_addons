# -*- coding: utf-8 -*-
"""Synthetic call transcripts with labelled, fictional card data.

Card numbers are random digits with a check digit, made in memory only: what
is stored is their shapes.
"""
import numpy as np

from odoo.addons.connect.models import card_guard
from odoo.addons.connect.models.card_guard import Token

from . import features

GENERATOR_VERSION = '1'

_DIGITS = 'zero one two three four five six seven eight nine'.split()
_MONTH_NAMES = ('January February March April May June July August September '
                'October November December').split()
_TEENS = ('ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen '
          'nineteen').split()
_TENS = 'twenty thirty forty fifty sixty seventy eighty ninety'.split()

_OPENERS = (
    'thank you for calling how can I help you', 'hi this is a message for the billing team',
    'good morning I would like to book for next week', 'hello I want to pay my invoice today',
    'yes I am calling about my order', 'hi there just returning your call',
    'we can take that payment over the phone', 'I need to reserve a room for Friday')
_FILLER_LINES = (
    'let me pull up your account', 'sure one moment please', 'can you hear me okay',
    'that works for me thanks', 'I will send you a confirmation email',
    'what day would you like to come in', 'sorry about the wait', 'is there anything else',
    'we are open until six tonight', 'call me back when you get a chance',
    'the total today is with tax', 'no problem at all have a great day')
_CARD_LEADS = (
    'the card number is', 'my credit card is', 'it is a visa number', 'okay the number on the card is',
    'here is my debit card', 'go ahead and take this', 'ready for the long number', 'card number',
    'and the mastercard number is')
_CVC_LEADS = (
    'security code is', 'the cvv is', 'three digit code is', 'the code on the back is',
    'and the cvc', 'back of the card says', '')
_EXPIRY_LEADS = (
    'expires', 'expiration date is', 'the exp date is', 'good through', 'and it expires',
    'valid thru', '')
_NEGATIVE_LINES = (
    ('my phone number is', 10), ('call me at', 10), ('the order number is', 9),
    ('account number', 12), ('the tracking number is', 16), ('invoice', 6),
    ('the zip code is', 5), ('extension', 4), ('reference number', 8),
    ('the total is dollars', 3), ('we can meet on the', 2), ('routing number', 9),
    ('confirmation number is', 11))
_BRANDS = (('4', 16), ('51', 16), ('55', 16), ('34', 15), ('37', 15), ('6011', 16), ('4', 13))


def _pick(rng, items):
    return items[int(rng.integers(len(items)))]


def card_number(rng, prefix=None, length=None):
    """Fictional digits of an issuer's shape with a valid check digit."""
    if prefix is None:
        prefix, length = _pick(rng, _BRANDS)
    digits = prefix + ''.join(str(int(rng.integers(10))) for _i in range(length - len(prefix) - 1))
    for check in '0123456789':
        if card_guard.luhn_valid(digits + check):
            return digits + check


def _group(digits, sizes):
    out, start = [], 0
    for size in sizes:
        out.append(digits[start:start + size])
        start += size
    return [part for part in out + [digits[start:]] if part]


def _spoken(rng, digits, doubles=True):
    words, index = [], 0
    while index < len(digits):
        if (doubles and index + 1 < len(digits) and digits[index] == digits[index + 1]
                and rng.random() < 0.5):
            words += ['double', _DIGITS[int(digits[index])]]
            index += 2
            continue
        words.append('oh' if digits[index] == '0' and rng.random() < 0.4
                     else _DIGITS[int(digits[index])])
        index += 1
    return words


def _number(rng, digits):
    """One of the ways a transcriber writes a long number."""
    groups = _group(digits, (4, 6) if len(digits) == 15 else (4, 4, 4))
    style = int(rng.integers(6))
    if style == 0:
        return _spoken(rng, digits)
    if style == 1:
        return groups
    if style == 2:
        return [digits]
    if style == 3:
        return ['-'.join(groups)]
    if style == 4:
        return [word for part in groups
                for word in ([part] if rng.random() < 0.5 else _spoken(rng, part))]
    return [word + (',' if rng.random() < 0.3 else '') for word in _spoken(rng, digits, False)]


def _below_hundred(value):
    if value < 10:
        return ['oh', _DIGITS[value]]
    if value < 20:
        return [_TEENS[value - 10]]
    tens, unit = divmod(value, 10)
    return [_TENS[tens - 2]] + ([_DIGITS[unit]] if unit else [])


def _pan(rng):
    digits = card_number(rng)
    kind = 'pan'
    words = _number(rng, digits)
    error = rng.random()
    if error < 0.08 and len(words) > 4:
        words.pop(int(rng.integers(1, len(words))))
        kind = 'pan_partial'
    elif error < 0.16:
        # A transcriber writes "for" and "to" where four and two were said.
        words = [{'four': 'for', 'two': 'to'}.get(word, word) if rng.random() < 0.3 else word
                 for word in words]
    elif error < 0.24:
        keep = int(rng.integers(12, len(digits)))
        words, kind = _number(rng, digits[:keep]), 'pan_partial'
    lead = _pick(rng, _CARD_LEADS).split()
    if words and rng.random() < 0.2:
        cut = int(rng.integers(1, max(2, len(words))))
        words = words[:cut] + ['um'] + words[cut:]
    return lead, words, kind


def _expiry(rng):
    month = int(rng.integers(1, 13))
    year = int(rng.integers(26, 36))
    style = int(rng.integers(5))
    if style == 0:
        words = ['%02d/%02d' % (month, year)]
    elif style == 1:
        words = [_MONTH_NAMES[month - 1]] + _below_hundred(year)
    elif style == 2:
        words = _below_hundred(month) + _below_hundred(year)
    elif style == 3:
        words = ['%02d' % month, '%02d' % year]
    else:
        words = [_MONTH_NAMES[month - 1], '20%02d' % year]
    return _pick(rng, _EXPIRY_LEADS).split(), words, 'expiry'


def _cvc(rng, length=3):
    digits = ''.join(str(int(rng.integers(10))) for _i in range(length))
    words = [digits] if rng.random() < 0.5 else _spoken(rng, digits, False)
    return _pick(rng, _CVC_LEADS).split(), words, 'cvc'


def _negative(rng):
    lead, size = _pick(rng, _NEGATIVE_LINES)
    digits = ''.join(str(int(rng.integers(10))) for _i in range(size))
    if 'phone' in lead or 'call' in lead:
        digits = '555' + '01' + digits[5:]
        words = _group(digits, (3, 3)) if rng.random() < 0.5 else _spoken(rng, digits)
    elif size > 12:
        words = _group(digits, (4, 4, 4))
    else:
        words = [digits] if rng.random() < 0.5 else _spoken(rng, digits)
    if lead == 'the total is dollars':
        return ['the', 'total', 'is'], ['$%s.%02d' % (digits, int(rng.integers(100)))]
    return lead.split(), words


def _call(rng):
    """``[(words, class)]`` phrases of one call."""
    phrases = [(_pick(rng, _OPENERS).split(), 0)]

    def chatter():
        if rng.random() < 0.6:
            phrases.append((_pick(rng, _FILLER_LINES).split(), 0))

    def labelled(made):
        lead, words, kind = made
        phrases.append((lead, 0))
        phrases.append((words, features.CLASS_ID[kind]))

    def negative():
        lead, words = _negative(rng)
        phrases.extend([(lead, 0), (words, 0)])

    chatter()
    if rng.random() < 0.35:
        negative()
    if rng.random() < 0.65:
        labelled(_pan(rng))
        chatter() if rng.random() < 0.3 else None
        if rng.random() < 0.75:
            labelled(_expiry(rng))
        if rng.random() < 0.7:
            labelled(_cvc(rng, 4 if rng.random() < 0.2 else 3))
    elif rng.random() < 0.3:
        labelled(_cvc(rng))
    chatter()
    if rng.random() < 0.35:
        negative()
    chatter()
    return phrases


def transcript(rng):
    """``(tokens, labels)`` of one synthetic call with times and segments."""
    tokens, labels = [], []
    clock, segment = 0, 0
    for words, kind in _call(rng):
        if not words:
            continue
        if tokens and rng.random() < 0.6:
            segment += 1
            clock += int(rng.integers(200, 1400))
        for index, word in enumerate(words):
            # A number can be split over two segments.
            if index and kind and rng.random() < 0.05:
                segment += 1
            length = int(rng.integers(180, 480))
            tokens.append(Token(word, clock, clock + length, segment))
            labels.append(kind)
            clock += length + int(rng.integers(20, 320))
    if rng.random() < 0.4:
        # Stored text carries no times.
        for token in tokens:
            token.start_ms = token.end_ms = None
    return tokens, labels


def _masked(tokens, labels, hits):
    """The call as it reads after the rules masked what they found."""
    out_tokens, out_labels, index = [], [], 0
    covered = {}
    for hit in hits:
        covered[hit.first] = hit
    while index < len(tokens):
        hit = covered.get(index)
        if hit is None:
            out_tokens.append(tokens[index])
            out_labels.append(labels[index])
            index += 1
            continue
        out_tokens.append(Token(
            card_guard._label(hit), tokens[index].start_ms, tokens[hit.last].end_ms,
            tokens[index].segment))
        out_labels.append(0)
        index = hit.last + 1
    return out_tokens, out_labels


def example(rng):
    tokens, labels = transcript(rng)
    if rng.random() < 0.2:
        hits = card_guard._combine(card_guard.scan(tokens))
        tokens, labels = _masked(tokens, labels, hits)
    return features.make_example(tokens, labels)


def examples(count, seed):
    """``count`` examples, the same for the same seed."""
    rng = np.random.default_rng(seed)
    return [example(rng) for _index in range(count)]
