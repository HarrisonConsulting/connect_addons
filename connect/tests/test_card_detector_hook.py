# -*- coding: utf-8 -*-
"""Extra detectors add to the rule detector and never take from it."""
import random
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from odoo.addons.connect.models import card_guard
from odoo.addons.connect.models.card_guard import Hit, Token

KINDS = ('pan', 'pan_partial', 'cvc', 'expiry')


def _card_number():
    """A fictional Luhn-valid number, made in memory only."""
    digits = [4] + [random.randrange(10) for _index in range(14)]
    total = sum(sum(divmod(value * (2 if index % 2 == 0 else 1), 10))
                for index, value in enumerate(reversed(digits)))
    return ''.join(map(str, digits + [(10 - total % 10) % 10]))


def _words(text):
    return [Token(word) for word in text.split()]


@tagged('post_install', '-at_install')
class TestCardDetectorHook(TransactionCase):

    def test_random_extra_hits_never_remove_or_narrow_a_rule_hit(self):
        number = _card_number()
        tokens = _words('my card number is %s expiry 04 29 security code 123 thanks' % number)
        rules = card_guard.scan(tokens)
        self.assertTrue(rules)
        for seed in range(200):
            rng = random.Random(seed)
            extra = []
            for _index in range(rng.randrange(1, 5)):
                first = rng.randrange(len(tokens))
                last = min(len(tokens) - 1, first + rng.randrange(4))
                extra.append(Hit(rng.choice(KINDS), first, last, 'medium'))
            hits = card_guard.scan(tokens, [lambda _tokens, extra=extra: extra])
            for rule in rules:
                self.assertTrue(any(
                    hit.kind == rule.kind and hit.first <= rule.first
                    and hit.last >= rule.last and hit.last4 == rule.last4
                    for hit in hits), seed)
            for added in extra:
                self.assertTrue(any(
                    hit.first <= added.first and hit.last >= added.last for hit in hits), seed)

    def test_extra_hits_only_add_to_masked_text(self):
        text = 'my card number is %s and the word banana' % _card_number()
        rule_only, _hits = card_guard.mask_text(text)

        def every_word(tokens):
            return [Hit('cvc', 0, len(tokens) - 1, 'low')]

        masked, hits = card_guard.mask_text(text, [every_word])
        self.assertIn(rule_only[rule_only.index('[card ending'):].split(']')[0], masked)
        self.assertNotIn('banana', masked)
        self.assertTrue(any(hit.learned for hit in hits))
        self.assertEqual(card_guard.mask_text(masked, [every_word])[0], masked)

    def test_recording_text_passes_through_the_hook(self):
        self.env['connect.settings'].sudo().set_param('card_guard', True)

        def banana(tokens):
            return [Hit('cvc', i, i, 'low') for i, token in enumerate(tokens)
                    if token.text == 'banana']

        detector = type(self.env['connect.card.detector'])
        with patch.object(detector, '_extra_detectors', lambda self: [banana]), \
                patch.object(detector, '_detector_version', lambda self: '1+test.1'):
            recording = self.env['connect.recording'].with_context(
                skip_transcription=True).create({'transcript': 'one banana please'})
            self.assertNotIn('banana', recording.transcript)
            self.assertEqual(recording.card_detector_version, '1+test.1')

    def test_extra_detectors_run_once_over_masked_text(self):
        calls = []

        def next_word(tokens):
            calls.append(len(tokens))
            free = [i for i, token in enumerate(tokens) if not token.text.startswith('[')]
            return [Hit('cvc', free[0], free[0], 'low')] if free else []

        masked, _hits = card_guard.mask_text('one two three', [next_word])
        self.assertEqual(len(calls), 1)
        self.assertEqual(masked, '[security code removed] two three')

    def test_a_learned_word_finding_leaves_no_text_behind(self):
        self.env['connect.settings'].sudo().set_param('card_guard', True)

        def timed_only(tokens):
            return [Hit('cvc', i, i, 'low') for i, token in enumerate(tokens)
                    if token.text == 'banana' and token.start_ms is not None]

        response = {
            'words': [{'word': 'banana', 'start': 1.0, 'end': 1.5}],
            'segments': [{'text': 'banana', 'start': 1.0, 'end': 1.5}],
        }
        detector = type(self.env['connect.card.detector'])
        with patch.object(detector, '_extra_detectors', lambda self: [timed_only]):
            recording = self.env['connect.recording'].with_context(
                skip_transcription=True).create({'status': 'completed'})
            lines, rows = recording._guard_transcript(response)
        self.assertNotIn('banana', lines)
        self.assertTrue(rows)
