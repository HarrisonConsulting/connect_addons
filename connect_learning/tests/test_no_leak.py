# -*- coding: utf-8 -*-
import logging
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from odoo.addons.queue_job.tests.common import trap_jobs

from ..learning import cnn
from .common import LearningCase, card_number, card_words


@tagged('post_install', '-at_install')
class TestNoLeak(LearningCase, TransactionCase):

    def test_logs_and_jobs_hold_no_card_digits(self):
        number = card_number(6)
        record = self.unguarded(transcript=' '.join(card_words(number)))
        self.params.set_param('connect_learning.train_on_own_data', 'True')
        model = self.version(promoted=True)
        run = self.env['connect.learning.run'].create({
            'kind': 'backfill', 'model_id': model.id, 'scope_voicemails': False,
            'cursor_model': 'connect.recording', 'cursor_id': record.id - 1})
        with self.assertLogs('odoo', level=logging.INFO) as logs, trap_jobs() as trap:
            run._enqueue()
            trained = self.env['connect.learning.model']._create_version(
                'card_cnn', {'synthetic': 60, 'valid': 20, 'test': 40, 'epochs': 1})
            trained._train()
            run._run_job()
            # The write backstop logs that it masked, and a failing classifier
            # logs that it failed.
            self.recording(transcript=' '.join(card_words(number)))
            with patch.object(cnn.CNN, 'probs', side_effect=ValueError(number)):
                self.recording(transcript=' '.join(card_words(number)))
        output = '\n'.join(logs.output)
        self.assertIn('Card classifier failed: ValueError', output)
        for piece in (number[:4], number[4:8], number[8:12], number[-4:]):
            self.assertNotIn(' %s ' % piece, output)
        self.assertNotIn(number, output)
        pieces = (number, number[:4], number[4:8], number[8:12], number[-4:])
        stored = []
        for model_name in ('connect.learning.example', 'connect.learning.feedback',
                           'connect.learning.redaction', 'connect.learning.run'):
            rows = self.env[model_name].search([])
            stored += [str(value) for row in rows.read() for name, value in row.items()
                       if name not in ('data', 'text_sha256', 'create_date', 'write_date')]
        for example in self.env['connect.learning.example'].search([])._load():
            stored += [str(getattr(example, name).tolist())
                       for name in ('ids', 'side', 'labels', 'rule', 'segments')]
        for value in stored:
            self.assertNotIn(number, value)
        for attachment in self.env['ir.attachment'].sudo().search(
                [('res_model', '=', 'connect.learning.example'), ('res_field', '=', 'data')]):
            for piece in pieces:
                self.assertNotIn(piece.encode(), attachment.raw)
        for job in trap.enqueued_jobs:
            self.assertEqual(job.recordset._name, 'connect.learning.run')
            self.assertFalse(job.args)
            self.assertFalse(job.kwargs)
