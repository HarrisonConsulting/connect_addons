# -*- coding: utf-8 -*-
"""Tokens as shapes over a closed vocabulary.

A digit run becomes its length here and the digits go no further, so nothing
built from these arrays can hold or rebuild a card number. Words outside the
lexicon become their length and case, so a call cannot be read back either.
"""
import re
from dataclasses import dataclass

import numpy as np

from odoo.addons.connect.models import card_guard

FEATURE_VERSION = '1'
CLASSES = ('O', 'pan', 'pan_partial', 'cvc', 'expiry')
CLASS_ID = {name: index for index, name in enumerate(CLASSES)}

LEXICON = tuple(dict.fromkeys('''
a about above account accounts actually add address after again against ago
agree all almost alright already also always am amex an and another any
anyone anything appointment approved are around as ask asking at
available away back balance bank be because been before being believe below
best better between big bill billing bit book booked booking both bring
business busy but buy by bye call callback called caller calling came can
cancel cannot card cards case cash cbv cell certainly change charge charged
charges check checking choose cid city close code codes collect come coming
company complete confirm confirmation contact continue copy correct cost
could course cover credit customer cvc cvv cvv2 date dates day days deal
debit declined delivery deposit did different digit digits directly discover
do does doing done down drop due during each earlier early easy either
email empty end english enough enter entire even evening ever every everyone
everything exactly exp expiration expire expired expires expiry
extension extra fax fee fees few fill final find fine finish first five
fix follow following for forward found friday from front full further
get getting give given go goes going good got great guess guy hand handle
happen happy has hate have having he hear heard hello help her here hey hi
him his hold holding home hope hot hour hours how however i i'd i'll
i'm i've idea if immediately in included information instead interested into
invoice is issue it it's its job just keep kind know knows last late later
least leave left less let let's letter like line list little live long look
looking lot love low made mail make making manager many mark mastercard may
maybe me mean meant meet member message might mind mine minute minutes miss
missed moment monday money month months more morning most move much must
my myself name near need needed needs never new next nice night no nobody
none nor not note nothing now number numbers of off offer office often oh
ok okay old on once one online only open option or order orders other our
out over own owner paid paper part partial pass past pay paying payment
payments people per perfect perhaps person phone pick place plan please
plus point possible prefer price print probably problem process product
provide pull purchase put question quick quickly quite quote rate rather
read reading ready real really reason receipt receive recent record
recording reference refund remember remove reply report request reserve
reservation resolve rest return review right ring room routing run said
sale same saturday save say saying schedule second secure security see seem
seen self sell send sending sent service set several shall share she ship
shipping short should show side sign since sir sit slash so some someone
something sometime soon sorry sort sound speak speaking special spell
spend spoke staff stand start state stay step still stop store street sub
subscription such sunday support sure system table take taken taking talk
team tell term than thank thanks that that's the their them then there
there's these they thing things think this those though three through
thursday ticket till time times to today together told tomorrow tonight too
took top total track tracking transaction transfer tried true try trying
tuesday turn twice two type under understand unit until up update upon us
use used using usually valid value verification verify very via visa visit
voice voicemail wait waiting want wanted was way we wednesday week weekend
weeks welcome well went were what when where whether which while who whom
whose why will wish with within without won't work working would wrong
written yeah year years yes yesterday yet you you'd you'll you're you've
your yourself zip zone
january february march april may june july august september october
november december
um uh er ah like dash hyphen comma space hmm yep nope mhm uhm
vee cee bee tee dee eee pee see sea are ess ex why zed
code. american express discover diners unionpay jcb
'''.replace('code.', '').split()))

_SPECIAL = ('<PAD>', '<PUNCT>', '<NUMCONT>', '<GROUP4>',
            '<CARD_ENDING>', '<CARD_REMOVED>', '<CVC_REMOVED>', '<EXPIRY_REMOVED>',
            '<DATA_REMOVED>', '<WITHHELD>')
_MAX_SHAPE = 19
_NUMERIC = tuple('<D%d>' % n for n in range(1, _MAX_SHAPE + 1)) + ('<D19+>',)
_SPOKEN = tuple('<S%d>' % n for n in range(1, _MAX_SHAPE + 1)) + ('<S19+>',)
_UNKNOWN = tuple('<W:%s:%s>' % (size, case)
                 for size in ('1', '4', '7', '10') for case in ('lower', 'title', 'upper', 'mixed'))
VOCAB = _SPECIAL + _NUMERIC + _SPOKEN + _UNKNOWN + tuple(
    word for word in LEXICON if not any(char.isdigit() for char in word) or word == 'cvv2')
WORD_ID = {word: index for index, word in enumerate(VOCAB)}

# Side channels, each a small bucket: gap to the previous word, segment start,
# distance to each kind of trigger, digits so far in the number run, inside a
# Luhn-valid window, spoken number.
SIDE_SIZES = (6, 2, 5, 5, 5, 5, 8, 2, 2)
SIDE_WIDTH = sum(SIDE_SIZES)

_LABEL_IDS = (
    ('[card ending', '<CARD_ENDING>'), ('[card number', '<CARD_REMOVED>'),
    ('[security code', '<CVC_REMOVED>'), ('[expiry', '<EXPIRY_REMOVED>'),
    ('[card data', '<DATA_REMOVED>'), ('[transcript withheld', '<WITHHELD>'))
_TRIGGERS = (card_guard._CARD_TRIGGERS, card_guard._CODE_TRIGGERS,
             card_guard._EXPIRY_TRIGGERS + ('expiry', 'expires', 'expiration', 'expire'),
             card_guard._NEGATIVE_TRIGGERS)
_GAP_EDGES = (200, 700, 1500, 2500)
_DISTANCE_EDGES = (1, 4, 11, 41)
_RUN_EDGES = (1, 3, 5, 9, 13, 17, 20)
_DIGITS_RE = re.compile(r'\d')


@dataclass
class Example:
    """One transcript as arrays: no text and no digits."""
    ids: np.ndarray
    side: np.ndarray
    labels: np.ndarray
    rule: np.ndarray
    segments: np.ndarray

    def __len__(self):
        return len(self.ids)


def _bucket(value, edges):
    return sum(value >= edge for edge in edges)


def _unknown_id(word):
    size = len(word)
    size = '1' if size < 4 else '4' if size < 7 else '7' if size < 10 else '10'
    case = ('lower' if word.islower() or not any(c.isalpha() for c in word)
            else 'upper' if word.isupper() else 'title' if word.istitle() else 'mixed')
    return WORD_ID['<W:%s:%s>' % (size, case)]


def _shape_id(count, spoken):
    name = 'S' if spoken else 'D'
    return WORD_ID['<%s%s>' % (name, count if count <= _MAX_SHAPE else '19+')]


def _numbers(words, tokens):
    """``{token: digits}`` for number starts and the tokens a number runs on."""
    starts, continued = {}, set()
    for item in card_guard._elements(words):
        if not isinstance(item, card_guard._Item):
            continue
        starts[item.first] = starts.get(item.first, 0) + len(item.digits)
        continued.update(range(item.first + 1, item.last + 1))
    return starts, continued - set(starts)


def encode(tokens):
    """``(ids, side, segments)`` of a list of ``card_guard.Token``."""
    size = len(tokens)
    ids = np.zeros(size, dtype=np.int16)
    side = np.zeros((size, len(SIDE_SIZES)), dtype=np.int8)
    segments = np.zeros(size, dtype=np.int32)
    words = card_guard._words(tokens)
    starts, continued = _numbers(words, tokens)

    for index, token in enumerate(tokens):
        lower = token.text.lower()
        word = lower.strip(card_guard._STRIP)
        label = next((name for prefix, name in _LABEL_IDS if lower.startswith(prefix)), None)
        if label:
            ids[index] = WORD_ID[label]
        elif index in starts:
            spoken = not _DIGITS_RE.search(token.text)
            ids[index] = _shape_id(starts[index], spoken)
            side[index, 8] = spoken
        elif index in continued:
            ids[index] = WORD_ID['<NUMCONT>']
        elif not word:
            ids[index] = WORD_ID['<PUNCT>']
        elif word in WORD_ID and not _DIGITS_RE.search(word):
            ids[index] = WORD_ID[word]
        else:
            ids[index] = _unknown_id(token.text.strip(card_guard._STRIP) or word)
        segments[index] = token.segment or 0
        if index:
            previous = tokens[index - 1]
            if token.start_ms is not None and previous.end_ms is not None:
                side[index, 0] = 1 + _bucket(token.start_ms - previous.end_ms, _GAP_EDGES)
            side[index, 1] = segments[index] != segments[index - 1]

    four = [i in starts and starts[i] == 4 and bool(_DIGITS_RE.search(tokens[i].text))
            for i in range(size)]
    for index in range(size):
        if four[index] and ((index and four[index - 1]) or (index + 1 < size and four[index + 1])):
            ids[index] = WORD_ID['<GROUP4>']

    for column, phrases in enumerate(_TRIGGERS, start=2):
        found = card_guard._find_triggers(words, phrases)
        # 4 means no such trigger anywhere near.
        side[:, column] = 4
        for first, last in found:
            for index in range(size):
                distance = max(0, first - index, index - last)
                side[index, column] = min(side[index, column], _bucket(distance, _DISTANCE_EDGES))

    for run in card_guard._runs(tokens, words):
        digits = card_guard._run_digits(run)
        count = 0
        for item in run:
            count += len(item.digits)
            side[item.first:item.last + 1, 6] = _bucket(count, _RUN_EDGES)
        for start, end, _brand in card_guard._pan_windows(digits):
            side[digits[start][1]:digits[end - 1][2] + 1, 7] = 1
    return ids, side, segments


def classes_of(size, hits):
    """Per-token class of ``hits``; a card number outranks the rest."""
    classes = np.zeros(size, dtype=np.int8)
    for hit in sorted(hits, key=lambda h: -card_guard._PRIORITY[h.kind]):
        classes[hit.first:hit.last + 1] = CLASS_ID[hit.kind]
    return classes


def make_example(tokens, labels=None, rule=None):
    """An ``Example``; without ``labels`` the rule hits are the labels."""
    ids, side, segments = encode(tokens)
    if rule is None:
        rule = classes_of(len(tokens), card_guard.scan(tokens))
    if labels is None:
        labels = rule.copy()
    return Example(ids, side, np.asarray(labels, dtype=np.int8),
                   np.asarray(rule, dtype=np.int8), segments)


def filler_mask(tokens):
    """Which tokens may sit inside a number without ending it."""
    return np.array([
        not token.text.strip(card_guard._STRIP)
        or token.text.lower().strip(card_guard._STRIP) in card_guard._FILLERS
        for token in tokens], dtype=bool)
