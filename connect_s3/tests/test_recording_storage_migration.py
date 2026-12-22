# -*- coding: utf-8 -*-
"""Archives the old redaction gate held start again, and failed refreshes are queued."""
import base64
import importlib.util
from pathlib import Path

from odoo.tests import TransactionCase, tagged


def _migration():
    path = Path(__file__).parents[1] / 'migrations' / '19.0.1.5.0' / 'post-migrate.py'
    spec = importlib.util.spec_from_file_location('connect_s3_gate_migration', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged('post_install', '-at_install')
class TestRecordingStorageMigration(TransactionCase):

    def setUp(self):
        super().setUp()
        settings = self.env['connect.settings'].search([], limit=1) \
            or self.env['connect.settings'].create({})
        settings.write({'recording_storage': 's3', 's3_bucket': 'test-recordings'})

    def _recording(self, error, attempts=5, s3_key=False, pending=False):
        recording = self.env['connect.recording'].with_context(skip_transcription=True).create({
            'status': 'completed',
            'recording_attachment': base64.b64encode(b'RIFFaudio'),
        })
        self.env.flush_all()
        self.env.cr.execute("""
            UPDATE connect_recording
               SET storage_error = %s, storage_attempts = %s, s3_key = %s, storage_pending = %s
             WHERE id = %s
        """, [error or None, attempts, s3_key or None, pending, recording.id])
        recording.invalidate_recordset()
        return recording

    def test_gate_holds_are_released_and_queued_again(self):
        held = self._recording('Redaction pending: pause and stop marks are not silenced on the copy')
        retired = self._recording('No S3 bucket configured')
        unrelated = self._recording('ClientError')
        _migration().migrate(self.env.cr, '19.0.1.4.4')
        self.env.invalidate_all()
        for recording in (held, retired):
            self.assertFalse(recording.storage_error)
            self.assertEqual(recording.storage_attempts, 0)
            self.assertTrue(recording.storage_pending)
        self.assertEqual(unrelated.storage_error, 'ClientError')
        self.assertEqual(unrelated.storage_attempts, 5)
        self.assertFalse(unrelated.storage_pending)

    def test_kept_keys_behind_a_failed_refresh_are_flagged_for_the_storage_cron(self):
        behind = self._recording('ValueError', attempts=0, s3_key='connect/recordings/a.wav')
        fine = self._recording(False, attempts=0, s3_key='connect/recordings/b.wav')
        _migration().migrate(self.env.cr, '19.0.1.4.4')
        self.env.invalidate_all()
        self.assertTrue(behind.storage_pending)
        self.assertFalse(fine.storage_pending)
