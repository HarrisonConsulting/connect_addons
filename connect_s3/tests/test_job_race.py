# -*- coding: utf-8 -*-
"""A recording reaches S3 while a carrier callback changes it."""
import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.connect.tests.common_race import WAV, RaceCase
from odoo.addons.connect.tools.job import job_transaction, run_item


@tagged('post_install', '-at_install')
class TestStorageRace(RaceCase):

    def _store(self, recording_id):
        """Run the storage job on one recording. Returns the bytes uploaded."""
        uploads = []
        self.deleted = []

        def upload(media, _bucket, _key, ExtraArgs=None):
            uploads.append(media.read())
            self.arrive()

        client = MagicMock()
        client.upload_fileobj.side_effect = upload
        client.delete_object.side_effect = lambda Bucket, Key: self.deleted.append(Key)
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

    def test_the_object_of_a_recording_deleted_during_the_upload_is_deleted(self):
        recording_id = self.committed_recording()
        self.during = [lambda env: env['connect.recording'].browse(recording_id).unlink()]
        with mute_logger('odoo.sql_db'):
            self.assertEqual(self._store(recording_id), [WAV])
        self.assertFalse(self.during)
        self.assertEqual(len(self.deleted), 1)
        with self.committed() as env:
            self.assertFalse(env['connect.recording'].browse(recording_id).exists())

    def test_the_object_of_a_media_deleted_during_the_upload_is_deleted(self):
        with self.committed() as env:
            message = env['connect.message'].create({
                'message_sid': 'SM' + self.tag, 'from_number': '+15550100', 'to_number': '+15550101',
                'body': 'photo', 'num_media': 1})
            message_id = message.id
            media_id = env['connect.message.media'].create({
                'message_id': message_id, 'content_type': 'image/png', 'content': base64.b64encode(b'png')}).id
        client = MagicMock()
        client.upload_fileobj.side_effect = lambda *_args, **_kwargs: self.arrive()
        settings = SimpleNamespace(s3_bucket='bucket', get_s3_client=lambda: client)
        self.during = [lambda env: env['connect.message.media'].browse(media_id).unlink()]
        Media = type(self.env['connect.message.media'])
        try:
            with self.job() as env, patch.object(Media, '_archive_mode', return_value='s3'), \
                    patch.object(Media, '_s3_settings', return_value=settings), \
                    mute_logger('odoo.sql_db'), job_transaction(env):
                media = env['connect.message.media'].browse(media_id)
                self.assertTrue(run_item(env, media._work_carrier_copy, media._carrier_copy_kept))
        finally:
            with self.committed() as env:
                env['connect.message'].browse(message_id).unlink()
        self.assertFalse(self.during)
        key = client.upload_fileobj.call_args.args[2]
        client.delete_object.assert_called_once_with(Bucket='bucket', Key=key)

    def test_rolled_back_unlink_keeps_the_s3_object(self):
        with self.committed() as env:
            message_id = env['connect.message'].create({
                'message_sid': 'SM' + self.tag, 'from_number': '+15550100', 'to_number': '+15550101',
                'body': 'photo', 'num_media': 1}).id
            media_id = env['connect.message.media'].create({
                'message_id': message_id, 'content_type': 'image/png', 's3_key': 'media/' + self.tag}).id
        client = MagicMock()
        settings = SimpleNamespace(s3_bucket='bucket', get_s3_client=lambda: client)
        Media = type(self.env['connect.message.media'])
        with patch.object(Media, '_s3_settings', return_value=settings):
            try:
                with self.job() as env:
                    env['connect.message'].browse(message_id).unlink()
                    env.cr.rollback()
                    env.cr.commit()
                client.delete_object.assert_not_called()
                with self.committed() as env:
                    self.assertEqual(env['connect.message.media'].browse(media_id).s3_key, 'media/' + self.tag)
            finally:
                with self.committed() as env:
                    env['connect.message'].browse(message_id).unlink()
        client.delete_object.assert_called_once_with(Bucket='bucket', Key='media/' + self.tag)
