# -*- coding: utf-8 -*-
"""The card data detector. Every card number here is a published test number."""
from odoo.tests import TransactionCase, tagged

from odoo.addons.connect.models.card_guard import (
    Token, luhn_valid, mask_html, mask_text, merge_spans, place, scan)


def _with_check_digit(prefix):
    return next(prefix + digit for digit in '0123456789' if luhn_valid(prefix + digit))


@tagged('post_install', '-at_install')
class TestCardGuard(TransactionCase):

    def _kinds(self, text):
        masked, hits = mask_text(text)
        self.assertEqual(mask_text(masked)[1], [], masked)
        return masked, [hit.kind for hit in hits]

    def test_a_number_in_digits_groups_and_speech_is_masked(self):
        for text in (
                'it is 4111111111111111 ok',
                'it is 4111 1111 1111 1111 ok',
                'it is 4111-1111-1111-1111 ok',
                'it is four one one one, um, one one one one, one one one one, '
                'one one one one ok',
                'it is four triple one double one double one double one double one '
                'double one double one ok',
                'it is forty one eleven eleven eleven eleven eleven eleven eleven ok'):
            masked, kinds = self._kinds(text)
            self.assertEqual(masked, 'it is [card ending 1111] ok', text)
            self.assertEqual(kinds, ['pan'], text)

    def test_other_issuers(self):
        for number, last in (('3782 822463 10005', '0005'),
                             ('5555 5555 5555 4444', '4444'),
                             ('6011 1111 1111 1117', '1117')):
            self.assertEqual(self._kinds(number)[0], '[card ending %s]' % last)

    def test_a_misheard_digit_needs_card_context_and_shows_no_last_four(self):
        masked, kinds = self._kinds('my card number is 4111 1111 1111 1112')
        self.assertEqual(masked, 'my card number is [card number removed]')
        self.assertEqual(kinds, ['pan_partial'])
        text = 'the thing is 4111 1111 1111 1112'
        self.assertEqual(self._kinds(text), (text, []))

    def test_phone_and_order_numbers_stay(self):
        for text in (
                'call me at three one seven five five five zero one two three',
                'my order number is ' + _with_check_digit('999999999999999')):
            self.assertEqual(self._kinds(text), (text, []))

    def test_a_security_code_needs_no_card_number(self):
        masked, kinds = self._kinds('the security code is one two three')
        self.assertEqual(masked, 'the security code is [security code removed]')
        self.assertEqual(kinds, ['cvc'])

    def test_expiry_and_code_after_a_number(self):
        for text in (
                '4111 1111 1111 1111 and oh four twenty seven',
                '4111 1111 1111 1111 good through april twenty seven',
                '4111 1111 1111 1111 expires 12 / 27'):
            self.assertEqual(self._kinds(text)[1], ['pan', 'expiry'], text)
        self.assertEqual(self._kinds('4111 1111 1111 1111 04/27 123')[1],
                         ['pan', 'expiry', 'cvc'])

    def test_timestamps_between_lines_do_not_split_a_number(self):
        masked, kinds = self._kinds(
            '00:00:01 my card is 4111 1111\n00:00:04 1111 1111 thanks')
        self.assertEqual(kinds, ['pan'])
        self.assertNotIn('1111 1111', masked)
        self.assertIn('00:00:04', masked)

    def test_masking_never_keeps_the_middle_digits(self):
        for text in (
                '4111 1111 1111 1111',
                'four one one one one one one one one one one one one one one one'):
            masked = mask_text('card ' + text)[0]
            self.assertEqual(masked, 'card [card ending 1111]')

    def test_html_keeps_its_markup(self):
        masked, hits = mask_html(
            '<p>Card <b>4111 1111</b> 1111 1111, security code <i>321</i>.</p>')
        self.assertTrue(hits)
        self.assertNotIn('4111', masked)
        self.assertNotIn('321', masked)
        self.assertIn('<p>Card <b>', masked)
        self.assertEqual(mask_html('<p>No numbers</p>'), ('<p>No numbers</p>', []))

    def test_spans_are_padded_clamped_and_merged(self):
        rows = merge_spans([
            place(100, 2000, 'pan', 'high', 'word', 5000),
            place(2500, 3000, 'cvc', 'high', 'segment', 5000),
            place(4800, 4900, 'expiry', 'high', 'word', 5000)])
        self.assertEqual(
            [(row['start_ms'], row['end_ms'], row['reason']) for row in rows],
            [(0, 3600, 'pan'), (0, 3600, 'cvc'), (4400, 5000, 'expiry')])

    def test_a_long_pause_ends_a_number(self):
        tokens = [Token('4111', 0, 500), Token('1111', 600, 900),
                  Token('1111', 6000, 6300), Token('1111', 6400, 6800)]
        self.assertEqual(scan(tokens), [])

    def test_a_number_read_in_groups_with_acknowledgements_is_masked(self):
        for text in (
                'card is 4111 1111 got it 1111 1111',
                'card 4111 mm-hmm 1111 mm-hmm 1111 mm-hmm 1111',
                'card 4111 uh-huh 1111 uh-huh 1111 uh-huh 1111',
                'card number 4111 then 1111 then 1111 then 1111',
                'card 4111 right 1111 alright 1111 next 1111',
                'card 4111 perfect go ahead 1111 perfect go ahead 1111 okay great 1111',
                'my card number is four one one one one one one one, got it, '
                'one one one one one one one one'):
            masked, kinds = self._kinds(text)
            self.assertEqual(kinds, ['pan'], text)
            self.assertRegex(masked, r'^(my )?card( is| number| number is)? \[card ending 1111\]$', text)

    def test_two_phone_numbers_joined_by_and_stay(self):
        # The first 16 digits of this pair are a published Visa test number.
        for text in (
                'you can reach me at 411 111 1111 and 111 111 0199',
                'you can reach me at 4111111111 and 1111110199',
                '411-111-1111, 111-111-0199',
                'numbers are 411 111 1111 and 111 111 0199'):
            self.assertEqual(self._kinds(text), (text, []))

    def test_payment_words_are_card_context(self):
        masked, kinds = self._kinds('I would like to pay, it is 4111 1111 1111 1112')
        self.assertEqual(kinds, ['pan_partial'])
        self.assertEqual(masked, 'I would like to pay, it is [card number removed]')
