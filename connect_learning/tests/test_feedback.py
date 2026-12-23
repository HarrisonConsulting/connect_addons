# -*- coding: utf-8 -*-
import hashlib

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from .common import LearningCase, card_number, card_words


@tagged('post_install', '-at_install')
class TestFeedback(LearningCase, TransactionCase):

    def _feedback(self, record, first, last, verdict, **values):
        sha = self.env['connect.learning.feedback'].review_payload(
            record._name, record.id, 'transcript')['sha']
        return self.env['connect.learning.feedback'].create(dict({
            'recording_id': record.id, 'field': 'transcript', 'token_first': first,
            'token_last': last, 'kind': 'cvc', 'verdict': verdict, 'text_sha256': sha}, **values))

    def test_add_masks_at_once_and_keeps_positions_only(self):
        record = self.recording(transcript='please take one two today')
        feedback = self._feedback(record, 2, 3, 'add')
        self.assertEqual(record.transcript, 'please take [security code removed] today')
        self.assertEqual(feedback.state, 'applied')
        self.assertEqual((feedback.char_start, feedback.char_end), (12, 19))
        stored = ' '.join(str(value) for value in feedback.read()[0].values())
        self.assertNotIn('one two', stored)
        self.assertEqual(record.card_scan_state, 'unplaced')
        self.assertTrue(self.env['connect.learning.redaction'].search(
            [('source_id', '=', record.id), ('source_model', '=', record._name)]))

    def test_reject_never_unmasks(self):
        number = card_number(4)
        record = self.recording(transcript=' '.join(card_words(number)))
        masked = record.transcript
        self.assertNotIn(number[:4], masked)
        self._feedback(record, 4, 4, 'reject', kind='pan')
        self.assertEqual(record.transcript, masked)

    def test_changed_text_marks_the_verdict_stale(self):
        record = self.recording(transcript='one banana please')
        feedback = self._feedback(record, 1, 1, 'add', text_sha256='0' * 64)
        self.assertEqual(feedback.state, 'stale')
        self.assertEqual(record.transcript, 'one banana please')

    def test_add_with_consent_keeps_a_confirmed_example(self):
        self.params.set_param('connect_learning.train_on_own_data', 'True')
        record = self.recording(transcript='please take one two today')
        feedback = self._feedback(record, 2, 3, 'add')
        example = feedback.example_id
        self.assertEqual(example.origin, 'review_confirmed')
        loaded = example._load()[0]
        self.assertEqual(loaded.labels.tolist(), [0, 0, 3, 3, 0])

    def test_add_needs_a_number_in_the_selection(self):
        record = self.recording(transcript='please take banana split today')
        with self.assertRaises(UserError):
            self._feedback(record, 2, 3, 'add')
        self.assertEqual(record.transcript, 'please take banana split today')

    def test_confirming_a_learned_finding_labels_it_positive(self):
        self.params.set_param('connect_learning.train_on_own_data', 'True')
        record = self.recording(transcript='please take banana split today')
        feedback = self._feedback(record, 2, 3, 'confirm')
        self.assertEqual(feedback.state, 'applied')
        self.assertEqual(feedback.example_id.origin, 'review_confirmed')
        self.assertEqual(feedback.example_id._load()[0].labels.tolist(), [0, 0, 3, 3, 0])

    def test_stored_digests_cannot_be_brute_forced(self):
        self.params.set_param('connect_learning.train_on_own_data', 'True')
        text = 'the code on the front is 4 8 2 ok'
        record = self.unguarded(transcript=text)
        feedback = self._feedback(record, 6, 8, 'add')
        self.assertNotIn('4 8 2', record.transcript)
        stored = {feedback.text_sha256, feedback.example_id.text_sha256}
        guesses = (
            text.replace('4 8 2', ' '.join('%03d' % code)) for code in range(1000))
        self.assertFalse(stored & {hashlib.sha256(guess.encode()).hexdigest() for guess in guesses})

    def test_a_call_and_its_recording_share_a_set(self):
        call = self.env['connect.call'].create({'direction': 'incoming', 'status': 'completed'})
        record = self.recording(call=call.id)
        Example = self.env['connect.learning.example']
        self.assertEqual(Example._split_key(record), Example._split_key(call))
