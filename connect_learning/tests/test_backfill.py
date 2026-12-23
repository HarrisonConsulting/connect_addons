# -*- coding: utf-8 -*-
import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from odoo.tests import TransactionCase, tagged

from .common import LearningCase, card_number, card_words, silence


@tagged('post_install', '-at_install')
class TestBackfill(LearningCase, TransactionCase):

    def setUp(self):
        super().setUp()
        self.model = self.version(promoted=True)
        self.number = card_number(9)
        self.text = ' '.join(card_words(self.number))
        self.records = self.env['connect.recording']
        for _index in range(3):
            self.records += self.unguarded(transcript=self.text)
        self.Run = self.env['connect.learning.run']
        self.startPatcher(patch.object(type(self.Run), '_enqueue', lambda _self: None))

    def _run(self, **values):
        return self.Run.create(dict({
            'kind': 'backfill', 'model_id': self.model.id, 'scope_voicemails': False,
            'batch_size': 2, 'cursor_model': 'connect.recording',
            'cursor_id': self.records[0].id - 1}, **values))

    def _finish(self, run):
        for _step in range(20):
            if run.state == 'done':
                return
            run._run_job()
        self.fail('run did not finish')

    def _ledger(self):
        return self.env['connect.learning.redaction'].search_count([
            ('source_model', '=', 'connect.recording'), ('source_id', 'in', self.records.ids)])

    def test_dry_run_writes_nothing(self):
        run = self._run(dry_run=True)
        self._finish(run)
        self.assertEqual((run.would_redact, run.redacted), (3, 0))
        self.assertEqual(set(self.records.mapped('transcript')), {self.text})
        self.assertFalse(self._ledger())
        self.assertFalse(self.records.card_span_ids)

    def test_real_run_masks_once(self):
        run = self._run()
        self._finish(run)
        self.assertEqual((run.redacted, run.audio_queued), (3, 0))
        for text in self.records.mapped('transcript'):
            self.assertNotIn(self.number[:4], text)
        held = self._ledger()
        self.assertEqual(held, 3)
        again = self._run()
        self._finish(again)
        self.assertEqual((again.redacted, self._ledger()), (0, held))

    def test_resumes_from_the_cursor_after_a_failed_batch(self):
        run = self._run()
        run._run_job()
        self.assertEqual(run.cursor_id, self.records[1].id)
        with patch.object(type(self.Run), '_backfill_records', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                run._run_job()
        self.assertEqual(run.cursor_id, self.records[1].id)
        self._finish(run)
        self.assertEqual((run.scanned, run.redacted), (3, 3))

    def test_re_transcription_queues_audio_for_timed_findings(self):
        words = card_words(self.number)
        client = MagicMock()
        client.audio.transcriptions.create.return_value = SimpleNamespace(
            words=[SimpleNamespace(word=word, start=1.0 + i, end=1.8 + i)
                   for i, word in enumerate(words)],
            segments=[SimpleNamespace(text=' '.join(words), start=1.0, end=1.0 + len(words))],
            duration=20.0, text=' '.join(words))
        self.startPatcher(patch.object(
            type(self.env['connect.settings']), 'get_openai_client', autospec=True,
            return_value=client))
        self.records.write({
            'recording_attachment': base64.b64encode(silence()), 'recording_filename': 'r.wav'})
        run = self._run(retranscribe=True)
        self._finish(run)
        self.assertGreaterEqual(run.audio_queued, 3)
