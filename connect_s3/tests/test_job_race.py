# -*- coding: utf-8 -*-
"""A recording reaches S3 while a carrier callback changes it."""
import base64
from types import SimpleNamespace
from unittest.mock import MagicMock

from odoo.tests import tagged

from odoo.addons.connect.tests.common_race import WAV, RaceCase
from odoo.addons.connect.tools.job import job_transaction, run_item


@tagged('post_install', '-at_install')
class TestStorageRace(RaceCase):

    def _store(self, recording_id):
        """Run the storage job on one recording. Returns the bytes uploaded."""
        uploads = []

        def upload(media, _bucket, _key, ExtraArgs=None):
            uploads.append(media.read())
            self.arrive()

        client = MagicMock()
        client.upload_fileobj.side_effect = upload
        client.head_object.side_effect = lambda **_kwargs: {'ContentLength': len(uploads[-1])}
        settings = SimpleNamespace(s3_bucket='bucket', get_s3_client=lambda: client)
        with self.job() as env, job_transaction(env):
            recording = env['connect.recording'].browse(recording_id)
            self.assertTrue(run_item(
                env, lambda: recording._store_pending(settings), recording._storage_raised))
        return uploads

    def test_the_upload_is_recorded_once_when_a_callback_changes_the_recording(self):
        recording_id = self.committed_recording()
        self.during = [lambda env: env['connect.recording'].browse(recording_id).write({'duration': 41})]
        self.assertEqual(self._store(recording_id), [WAV])
        self.assertFalse(self.during)
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertTrue(recording.s3_key)
            self.assertEqual(recording.duration, 41)
            self.assertFalse(recording.storage_pending)
            self.assertFalse(recording.storage_error)
            self.assertEqual(base64.b64decode(recording.recording_attachment), WAV)
            # The test bucket does not exist, so nothing is deleted from it.
            recording.with_context(connect_storage_write=True).s3_key = False
