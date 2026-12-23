# -*- coding: utf-8 -*-
"""Find card data in transcribed speech and text, and mask it.

Pure Python: no ORM. The input is a token stream, either words with their
audio times or the whitespace tokens of a text. A hit names a token range and
never carries the full number.

Known limits: a spoken correction is masked as one run; a number read in
groups with other talk between them is joined only near a card word; a misheard
number word ("for", "to") is not read as a digit.
"""
import re
from dataclasses import dataclass

DETECTOR_VERSION = '1'

PAD_BEFORE_MS = 400
PAD_AFTER_MS = 600
RUN_GAP_MS = 2500
CONTEXT_TOKENS = 40
CONTEXT_MS = 20000
CODE_TOKENS = 15
CODE_MS = 10000
MAX_FILLERS = 3
JOIN_WORDS = 6
JOIN_GAP_MS = 8000
JOIN_MIN_DIGITS = 3
MASK_PASSES = 4

WITHHELD = '[transcript withheld: card check did not finish]'
DATA_REMOVED = '[card data removed]'
_LABEL = (r'\[(?:card ending \d{4}|card number removed|security code removed|'
          r'expiry removed|card data removed|transcript withheld[^\]]*)\]')
_TOKEN_RE = re.compile(r'(?P<label>%s)|(?P<word>(?:(?!%s)\S)+)' % (_LABEL, _LABEL))
_TIMESTAMP_RE = re.compile(r'^\d{1,2}:\d{2}:\d{2}$')
_DIGIT_GROUP_RE = re.compile(r'^\d+(?:[-,.–—]\d+)*$')
_DATE_RE = re.compile(r'^(\d{1,2})/(\d{2}|\d{4})$')
_STRIP = '!"#$%&\'()*+,-./:;<=>?@[\\]^_`{|}~“”‘’…–—'

_UNITS = {word: str(value) for value, word in enumerate(
    'zero one two three four five six seven eight nine'.split())}
_UNITS.update({'oh': '0', 'o': '0'})
_TEENS = {word: str(value) for value, word in enumerate(
    'ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split(), 10)}
_TENS = {word: str(value) for value, word in enumerate(
    'twenty thirty forty fifty sixty seventy eighty ninety'.split(), 2)}
_MONTHS = {word: value for value, word in enumerate(
    'january february march april may june july august september october '
    'november december'.split(), 1)}
_FILLERS = frozenset((
    'um uh er ah like ok okay so and is it\'s that\'s the number dash hyphen comma '
    'space sorry hmm yeah yes wait slash its thats of mm mm-hmm mmhmm mhm uh-huh '
    'got it right alright then next ok-then').split())

_CARD_TRIGGERS = (
    'card', 'cards', 'credit', 'debit', 'visa', 'mastercard', 'amex', 'american express',
    'discover', 'card number', 'long number', 'on the front', 'pay', 'paying',
    'payment', 'charge', 'billing')
_CODE_TRIGGERS = (
    'cvc', 'cvv', 'cvv2', 'cid', 'c v v', 'see vee vee', 'cbv', 'security code',
    'verification', 'three digit code', 'four digit code', '3 digit code',
    '4 digit code', 'code on the back', 'back of the card')
_EXPIRY_TRIGGERS = (
    'exp date', 'valid thru', 'valid through', 'good through', 'good thru',
    'good till', 'good til')
_NEGATIVE_TRIGGERS = (
    'phone number', 'call me at', 'reach me at', 'reach me on', 'callback',
    'order number', 'account number',
    'invoice', 'tracking', 'routing', 'confirmation', 'reference', 'zip', 'extension')

_PRIORITY = {'pan': 0, 'pan_partial': 1, 'cvc': 2, 'expiry': 3}
_CONFIDENCE_RANK = {'high': 0, 'medium': 1, 'low': 2}


@dataclass
class Token:
    text: str
    start_ms: int = None
    end_ms: int = None
    segment: int = None


@dataclass
class Hit:
    kind: str
    first: int
    last: int
    confidence: str = 'high'
    brand: str = None
    last4: str = None
    learned: bool = False


@dataclass
class TextHit:
    kind: str
    first_chunk: int
    last_chunk: int
    confidence: str
    learned: bool = False


@dataclass
class _Item:
    digits: str
    first: int
    last: int
    date: tuple = None
    lead: bool = False


def luhn_valid(digits):
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def card_brand(digits):
    """The issuer whose prefix and length ``digits`` has, or None."""
    size = len(digits)
    head2, head3, head4 = int(digits[:2]), int(digits[:3]), int(digits[:4])
    if digits[0] == '4' and size in (13, 16, 19):
        return 'visa'
    if size == 16 and (51 <= head2 <= 55 or 2221 <= head4 <= 2720):
        return 'mastercard'
    if size == 15 and head2 in (34, 37):
        return 'amex'
    if 16 <= size <= 19 and (head4 == 6011 or 644 <= head3 <= 649 or head2 == 65):
        return 'discover'
    if size == 14 and (head2 in (36, 38) or 300 <= head3 <= 305):
        return 'diners'
    if 16 <= size <= 19 and 3528 <= head4 <= 3589:
        return 'jcb'
    if 16 <= size <= 19 and head2 == 62:
        return 'unionpay'
    return None


# -- words, triggers and digit runs -------------------------------------------

def _is_number_word(word):
    return bool(word in _UNITS or word in _TEENS or word in _TENS
                or word in ('hundred', 'double', 'triple') or _DIGIT_GROUP_RE.match(word))


def _words(tokens):
    """``(word, token index)`` pairs, lower case and without outer punctuation."""
    words = []
    for index, token in enumerate(tokens):
        if token.text.startswith('['):
            words.append((token.text.lower(), index))
            continue
        word = token.text.lower().replace('’', "'").strip(_STRIP)
        if not word:
            continue
        parts = word.split('-')
        if (len(parts) > 1 and not _DIGIT_GROUP_RE.match(word)
                and all(_is_number_word(part) for part in parts)):
            words.extend((part, index) for part in parts)
        else:
            words.append((word, index))
    return words


def _elements(words):
    """The word stream as digit items, fillers (None) and breaks (False)."""
    elements = []
    position = 0

    def word_at(offset):
        return words[offset][0] if offset < len(words) else ''

    def below_hundred(offset):
        """Digits and words used by a teen, a ten with its unit, or a unit."""
        word = word_at(offset)
        if word in _TEENS:
            return _TEENS[word], 1
        if word in _TENS:
            unit = _UNITS.get(word_at(offset + 1))
            if unit and unit != '0':
                return _TENS[word] + unit, 2
            return _TENS[word] + '0', 1
        if word in _UNITS:
            return _UNITS[word], 1
        return None, 0

    while position < len(words):
        word, token = words[position]
        digits, used, date = None, 1, None
        match = _DATE_RE.match(word)
        if match:
            date = (int(match.group(1)), int(match.group(2)))
            digits = match.group(1) + match.group(2)
        elif _DIGIT_GROUP_RE.match(word):
            digits = re.sub(r'\D', '', word)
        elif word in ('double', 'triple'):
            following = word_at(position + 1)
            single = _UNITS.get(following) or (
                following if len(following) == 1 and following.isdigit() else None)
            if single is not None:
                digits, used = single * (2 if word == 'double' else 3), 2
        elif word in _UNITS and word_at(position + 1) == 'hundred':
            tail, tail_used = below_hundred(position + 2)
            digits = _UNITS[word] + (tail or '').zfill(2)
            used = 2 + tail_used
        else:
            digits, used = below_hundred(position)
            used = used or 1
        if digits is not None:
            elements.append(_Item(digits, token, words[position + used - 1][1], date))
        elif word in _FILLERS:
            elements.append(None)
        else:
            elements.append(False)
        position += used
    return elements


def _runs(tokens, words):
    runs, run, fillers = [], [], 0

    def close():
        nonlocal run
        if run:
            runs.append(run)
        run = []

    for element in _elements(words):
        if isinstance(element, _Item):
            if run:
                previous = tokens[run[-1].last].end_ms
                current = tokens[element.first].start_ms
                if previous is not None and current is not None and current - previous > RUN_GAP_MS:
                    close()
            element.lead = not run or fillers > 0
            run.append(element)
            fillers = 0
        elif element is None:
            fillers += 1
            if fillers > MAX_FILLERS:
                close()
        else:
            close()
            fillers = 0
    close()
    return runs


def _joinable(tokens, words, left, right, negative):
    """True when digit run ``right`` can carry on the number in run ``left``."""
    first, second = left[-1].last, right[0].first
    between = [word for word, index in words if first < index < second]
    if len(between) > JOIN_WORDS or any(word.startswith('[') for word in between):
        return False
    if any(first < trigger[0] and trigger[1] < second for trigger in negative):
        return False
    end, start = tokens[first].end_ms, tokens[second].start_ms
    return end is None or start is None or start - end <= JOIN_GAP_MS


def _join_card_runs(tokens, words, runs, card, negative):
    """Join the groups of a card number that other talk broke apart.

    Only near a card word, and only up to the 19 digits of a card number. The
    first join that is a whole card number wins, else the longest one.
    """
    joined, position = [], 0
    while position < len(runs):
        first = runs[position]
        take, total = position, len(_run_digits(first))
        following = position + 1
        while (JOIN_MIN_DIGITS <= total < 19 and following < len(runs)
               and len(_run_digits(first)) < 13):
            size = len(_run_digits(runs[following]))
            if (size < JOIN_MIN_DIGITS or total + size > 19
                    or not _joinable(tokens, words, runs[following - 1], runs[following], negative)):
                break
            total += size
            span = (first[0].first, runs[following][-1].last)
            if total >= 13 and _card_context(tokens, card, negative, span):
                take = following
                text = ''.join(
                    item.digits for run in runs[position:following + 1] for item in run)
                if card_brand(text) and luhn_valid(text):
                    break
            following += 1
        joined.append([item for run in runs[position:take + 1] for item in run])
        position = take + 1
    return joined


def _find_triggers(words, phrases):
    split = [phrase.split() for phrase in phrases]
    found = []
    plain = [word for word, _index in words]
    for start in range(len(words)):
        for phrase in split:
            if plain[start:start + len(phrase)] == phrase:
                found.append((words[start][1], words[start + len(phrase) - 1][1]))
    return found


# -- distances ----------------------------------------------------------------

def _after(tokens, earlier_last, later_first, max_ms, max_tokens):
    """True when ``later_first`` follows ``earlier_last`` inside the window."""
    if later_first <= earlier_last:
        return False
    end, start = tokens[earlier_last].end_ms, tokens[later_first].start_ms
    if end is not None and start is not None:
        return start - end <= max_ms
    return later_first - earlier_last <= max_tokens


def _near(tokens, a, b, max_ms=CONTEXT_MS, max_tokens=CONTEXT_TOKENS):
    """True when token ranges ``a`` and ``b`` touch or sit inside the window."""
    if a[1] < b[0]:
        return _after(tokens, a[1], b[0], max_ms, max_tokens)
    if b[1] < a[0]:
        return _after(tokens, b[1], a[0], max_ms, max_tokens)
    return True


def _distance(a, b):
    return max(0, a[0] - b[1], b[0] - a[1])


def _closest(tokens, triggers, span):
    distances = [_distance(span, trigger) for trigger in triggers
                 if _near(tokens, span, trigger)]
    return min(distances) if distances else None


def _card_context(tokens, card, negative, span):
    """True when a card word is near ``span`` and nothing else names the digits."""
    trigger = _closest(tokens, card, span)
    excluded = _closest(tokens, negative, span)
    return trigger is not None and (excluded is None or excluded >= trigger)


# -- rules --------------------------------------------------------------------

def _valid_year(year):
    return 20 <= year <= 45 or 2020 <= year <= 2045


def _is_expiry(digits, allow_short):
    if len(digits) == 4:
        month, year = digits[:2], digits[2:]
    elif len(digits) == 6:
        month, year = digits[:2], digits[2:]
    elif len(digits) == 3 and allow_short:
        month, year = digits[:1], digits[1:]
    else:
        return False
    return 1 <= int(month) <= 12 and _valid_year(int(year))


def _run_digits(run):
    """One ``(digit, first token, last token)`` per digit of a run."""
    return [(digit, item.first, item.last) for item in run for digit in item.digits]


def _hit_over(kind, digits, confidence='high', brand=None, last4=None):
    return Hit(kind, digits[0][1], digits[-1][2], confidence, brand, last4)


def _pan_windows(digits):
    """Non-overlapping Luhn-valid branded windows, longest first."""
    text = ''.join(digit[0] for digit in digits)
    found = []
    for size in range(19, 12, -1):
        for start in range(len(text) - size + 1):
            window = text[start:start + size]
            brand = card_brand(window)
            # A 13 digit Visa inside a longer run is more likely the front of
            # a misheard 16 digit number, whose last four are not these.
            if brand == 'visa' and size == 13 and size != len(text):
                continue
            if not brand or not luhn_valid(window):
                continue
            if any(start < b and a < start + size for a, b, _brand in found):
                continue
            found.append((start, start + size, brand))
    return sorted(found)


def _on_groups(run, start, end):
    """True when digits ``start`` to ``end`` of ``run`` are whole spoken groups.

    A run said in one breath is bounded by its items instead. Two phone numbers
    joined by "and" hold card shaped windows that cross from one into the other.
    """
    starts, ends, leads, offset = [], [], [], 0
    for item in run:
        starts.append(offset)
        if item.lead:
            leads.append(offset)
        offset += len(item.digits)
        ends.append(offset)
    if len(leads) > 1:
        starts, ends = leads, leads[1:] + [offset]
    return start in starts and end in ends


def _tail_hits(digits):
    """What follows a card number in the same run: expiry, code, or both."""
    text = ''.join(digit[0] for digit in digits)
    if len(text) < 3:
        return []
    if len(text) in (7, 8) and _is_expiry(text[:4], False):
        return [_hit_over('expiry', digits[:4]), _hit_over('cvc', digits[4:])]
    if _is_expiry(text, False):
        return [_hit_over('expiry', digits)]
    return [_hit_over('cvc', digits)]


def scan(tokens, extra=()):
    """Card data in ``tokens``, as ``Hit`` rows ordered by position.

    Each ``extra`` detector is a callable ``tokens -> [Hit]``. Their hits add
    to the rule hits and never remove or narrow one.
    """
    hits = _scan_rules(tokens)
    if not extra:
        return hits
    return _union(hits, [hit for detector in extra for hit in detector(tokens)])


def _union(rules, others):
    """``rules`` widened by overlapping hits of their kind, plus the rest."""
    hits = [Hit(**vars(hit)) for hit in rules]
    added = []
    for other in others:
        overlapping = [hit for hit in hits if hit.kind == other.kind
                       and hit.first <= other.last and other.first <= hit.last]
        if not overlapping:
            added.append(Hit(other.kind, other.first, other.last, other.confidence, learned=True))
            continue
        for hit in overlapping:
            hit.first = min(hit.first, other.first)
            hit.last = max(hit.last, other.last)
    return sorted(hits + added, key=lambda hit: (hit.first, _PRIORITY[hit.kind], hit.learned))


def _scan_rules(tokens):
    """Card data the rules find in ``tokens``."""
    words = _words(tokens)
    runs = _runs(tokens, words)
    card = _find_triggers(words, _CARD_TRIGGERS)
    code = _find_triggers(words, _CODE_TRIGGERS)
    negative = _find_triggers(words, _NEGATIVE_TRIGGERS)
    expiry = _find_triggers(words, _EXPIRY_TRIGGERS)
    expiry += [(index, index) for word, index in words if word.startswith('expir')]

    hits = []
    pans = [(index, index) for word, index in words
            if word.startswith(('[card ending', '[card number removed'))]
    others = []
    for run in _join_card_runs(tokens, words, runs, card, negative):
        digits = _run_digits(run)
        text = ''.join(digit[0] for digit in digits)
        span = (run[0].first, run[-1].last)
        windows = _pan_windows(digits)
        if windows and not _card_context(tokens, card, negative, span):
            windows = [window for window in windows if _on_groups(run, window[0], window[1])]
        if windows:
            for start, end, brand in windows:
                hit = _hit_over('pan', digits[start:end], 'high', brand, text[end - 4:end])
                hits.append(hit)
                pans.append((hit.first, hit.last))
            hits.extend(_tail_hits(digits[windows[-1][1]:]))
            continue
        if len(text) >= 12 and _card_context(tokens, card, negative, span):
            if 13 <= len(text) <= 19 and luhn_valid(text) and not card_brand(text):
                hits.append(_hit_over('pan', digits, 'medium', None, text[-4:]))
            else:
                hits.append(_hit_over('pan_partial', digits, 'medium'))
            pans.append(span)
            continue
        others.append(run)

    month_at = {index: index for word, index in words if word in _MONTHS}
    for run in others:
        digits = _run_digits(run)
        text = ''.join(digit[0] for digit in digits)
        span = (run[0].first, run[-1].last)
        near_pan = any(_near(tokens, pan, span) for pan in pans)
        after_pan = any(_after(tokens, pan[1], span[0], CONTEXT_MS, CONTEXT_TOKENS)
                        for pan in pans)
        code_distance = min((span[0] - trig[1] for trig in code
                             if _after(tokens, trig[1], span[0], CODE_MS, CODE_TOKENS)),
                            default=None)
        expiry_distance = _closest(tokens, expiry, span)
        expiry_context = near_pan or expiry_distance is not None
        code_first = code_distance is not None and (
            expiry_distance is None or code_distance <= expiry_distance)

        month = next((month_at[index] for index in (span[0] - 1, span[0] - 2)
                      if index in month_at), None)
        if (month is not None and expiry_context and len(text) in (2, 4)
                and _valid_year(int(text))):
            hits.append(Hit('expiry', month, span[1]))
        elif code_first and len(text) in (3, 4):
            hits.append(_hit_over('cvc', digits))
        elif expiry_context and (
                _is_expiry(text, expiry_distance is not None)
                or any(item.date and 1 <= item.date[0] <= 12 and _valid_year(item.date[1])
                       for item in run)):
            hits.append(_hit_over('expiry', digits))
        elif after_pan and len(text) in (3, 4):
            hits.append(_hit_over('cvc', digits))
        elif after_pan and len(text) in (7, 8) and _is_expiry(text[:4], False):
            hits.extend(_tail_hits(digits))
    return sorted(hits, key=lambda hit: (hit.first, _PRIORITY[hit.kind]))


# -- audio spans --------------------------------------------------------------

def merge_intervals(intervals):
    """Union of ``(start_ms, end_ms)``; an end of None runs to the end."""
    merged = []
    for start, end in sorted(intervals, key=lambda item: item[0]):
        if merged and (merged[-1][1] is None or start <= merged[-1][1]):
            if merged[-1][1] is not None and (end is None or end > merged[-1][1]):
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def place(start_ms, end_ms, kind, confidence, placed_by, duration_ms=None):
    """A padded span, clamped to the audio."""
    start = max(0, start_ms - PAD_BEFORE_MS)
    end = end_ms + PAD_AFTER_MS
    if duration_ms:
        end = min(end, duration_ms)
    return {'start_ms': start, 'end_ms': end, 'reason': kind,
            'confidence': confidence, 'placed_by': placed_by}


def merge_spans(spans):
    """Merge placed spans, keeping one row per reason in each stretch."""
    rows = []
    for start, end in merge_intervals([(s['start_ms'], s['end_ms']) for s in spans]):
        inside = [s for s in spans if s['start_ms'] >= start and s['end_ms'] <= end]
        for reason in sorted({s['reason'] for s in inside}, key=_PRIORITY.get):
            same = [s for s in inside if s['reason'] == reason]
            rows.append({
                'start_ms': start, 'end_ms': end, 'reason': reason,
                'confidence': min((s['confidence'] for s in same), key=_CONFIDENCE_RANK.get),
                'placed_by': 'word' if any(s['placed_by'] == 'word' for s in same) else 'segment',
            })
    return rows


# -- text ---------------------------------------------------------------------

def _label(hit):
    if hit.kind == 'pan' and hit.last4:
        return '[card ending %s]' % hit.last4
    return {'pan': '[card number removed]', 'pan_partial': '[card number removed]',
            'cvc': '[security code removed]', 'expiry': '[expiry removed]'}[hit.kind]


def _tokenize(chunks):
    """Tokens of every chunk and where each sits. Timestamps are not speech."""
    tokens, places = [], []
    for number, chunk in enumerate(chunks):
        for match in _TOKEN_RE.finditer(chunk):
            if _TIMESTAMP_RE.match(match.group()):
                continue
            tokens.append(Token(match.group(), segment=number))
            places.append((number, match.start(), match.end()))
    return tokens, places


def _combine(hits):
    """One replacement per stretch of tokens; the stronger kind names it."""
    combined = []
    for hit in hits:
        if combined and hit.first <= combined[-1].last:
            held = combined[-1]
            if held.learned and not hit.learned:
                held.kind, held.confidence = hit.kind, hit.confidence
                held.brand, held.last4, held.learned = hit.brand, hit.last4, False
            held.last = max(held.last, hit.last)
            continue
        combined.append(Hit(**vars(hit)))
    return combined


def _replace(chunks, places, hits):
    edits = {}
    for hit in _combine(hits):
        groups = []
        for index in range(hit.first, hit.last + 1):
            number, start, end = places[index]
            previous = groups[-1] if groups else None
            if previous and previous[0] == number and not re.search(
                    r'\d{1,2}:\d{2}:\d{2}', chunks[number][previous[2]:start]):
                previous[2] = end
            else:
                groups.append([number, start, end])
        for number, start, end in groups:
            piece = chunks[number][start:end]
            start += len(piece) - len(piece.lstrip(_STRIP))
            end -= len(piece) - len(piece.rstrip(_STRIP))
            edits.setdefault(number, []).append((start, end, _label(hit)))
    out = list(chunks)
    for number, changes in edits.items():
        for start, end, label in sorted(changes, reverse=True):
            out[number] = out[number][:start] + label + out[number][end:]
    return out


def mask_chunks(chunks, extra=()):
    """Mask card data in consecutive pieces of one text, scanning across them.

    Returns the masked pieces and a ``TextHit`` per finding. The rules run
    first and repeat until they find nothing, so masking the result again
    changes nothing. The ``extra`` detectors then run once on what the rules
    left, so they can only add and a label they place draws no further ones.
    """
    found = []
    chunks = list(chunks)
    scans = [(_scan_rules, MASK_PASSES)]
    if extra:
        scans.append((_learned_scan(extra), 1))
    for detect, passes in scans:
        for _pass in range(passes):
            tokens, places = _tokenize(chunks)
            hits = detect(tokens)
            if not hits:
                break
            found.extend(
                TextHit(hit.kind, places[hit.first][0], places[hit.last][0],
                        hit.confidence, hit.learned)
                for hit in hits)
            chunks = _replace(chunks, places, hits)
    return chunks, found


def _learned_scan(extra):
    """The ``extra`` detectors as one pass that leaves existing labels alone."""
    def detect(tokens):
        hits = []
        for hit in _union([], [hit for detector in extra for hit in detector(tokens)]):
            start = None
            for index in range(hit.first, hit.last + 2):
                free = index <= hit.last and not tokens[index].text.startswith('[')
                if free and start is None:
                    start = index
                elif not free and start is not None:
                    hits.append(Hit(hit.kind, start, index - 1, hit.confidence, learned=True))
                    start = None
        return sorted(hits, key=lambda hit: (hit.first, _PRIORITY[hit.kind]))
    return detect


def mask_text(text, extra=()):
    """``(masked text, hits)`` for a plain string."""
    if not text:
        return text, []
    chunks, hits = mask_chunks([str(text)], extra)
    return (chunks[0] if hits else text), hits


def mask_html(value, extra=()):
    """``mask_text`` over the text nodes of an HTML value only."""
    if not value or '<' not in str(value):
        return mask_text(value, extra)
    from lxml import etree, html
    from markupsafe import Markup

    root = html.fragment_fromstring(str(value), create_parent='div')
    slots = []
    for element in root.iter():
        if isinstance(element.tag, str) and element.text:
            slots.append((element, 'text'))
        if element is not root and element.tail:
            slots.append((element, 'tail'))
    # lxml iterates elements in document order, but a tail follows its
    # element's children; order the slots as a reader meets them.
    order = {}
    for event, element in etree.iterwalk(root, events=('start', 'end')):
        order[(element, 'text' if event == 'start' else 'tail')] = len(order)
    slots.sort(key=order.get)
    chunks, hits = mask_chunks([getattr(element, name) for element, name in slots], extra)
    if not hits:
        return value, []
    for (element, name), chunk in zip(slots, chunks):
        setattr(element, name, chunk)
    out = html.tostring(root, encoding='unicode')[len('<div>'):-len('</div>')]
    return (Markup(out) if isinstance(value, Markup) else out), hits
