# -*- coding: utf-8 -*-
"""In S3 mode the carrier copy goes only after the object reads back with its checksum."""
import base64
import hashlib
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

from odoo.addons.connect.models.media_fetch import MediaGoneError
from odoo.tests import TransactionCase, new_test_user, tagged

AUDIO = b'RIFF\x24\x00\x00\x00WAVEfmt s3-archived-audio'


@tagged('post_install', '-at_install')
class TestS3CarrierDelete(TransactionCase):

    def setUp(self):
        super().setUp()
        self.settings = self.env['connect.settings'].search([], limit=1) \
            or self.env['connect.settings'].create({})
        self.settings.write({
            'recording_storage': 's3', 's3_bucket': 'test-recordings',
            'delete_provider_recording': True,
        })
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.delete_provider_recording', 'True')
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', False)
        self.stored = {}
        self.client = MagicMock()
        self.client.upload_fileobj.side_effect = self._upload
        self.client.head_object.side_effect = lambda Bucket, Key: {
            'ContentLength': len(self.stored.get(Key, b''))}
        self.client.download_fileobj.side_effect = self._download
        self.deleted = []
        Recording = type(self.env['connect.recording'])
        self.startPatcher(patch.object(
            type(self.settings), 'get_s3_client', return_value=self.client))
        self.startPatcher(patch.object(
            Recording, '_provider_owns_copy', autospec=True, return_value=True))
        self.startPatcher(patch.object(
            Recording, '_provider_delete_copy', autospec=True,
            side_effect=lambda rec: self.deleted.append(rec.sid) or True))
        self.startPatcher(patch.object(
            type(self.env['ir.cron']), '_commit_progress', autospec=True, return_value=60.0))

    def _upload(self, media, bucket, key, ExtraArgs=None):
        self.stored[key] = media.read()

    def _download(self, bucket, key, output):
        if key not in self.stored:
            raise ClientError({'Error': {'Code': '404', 'Message': 'missing'}}, 'GetObject')
        output.write(self.stored[key])

    def _recording(self):
        return self.env['connect.recording'].with_context(skip_transcription=True).create({
            'sid': 'RE00000000000000000000000000000042',
            'status': 'completed',
            'media_url': 'https://carrier.test/RE42',
            'recording_attachment': base64.b64encode(AUDIO),
        })

    def _run_kept(self):
        with self.assertLogs('odoo.addons.connect.models.carrier_copy', level='WARNING'):
            self.env['connect.recording']._cron_delete_provider_recordings()

    def _archive_and_delete(self, rec):
        rec._migrate_to_s3(self.settings)
        self.env['connect.recording']._cron_delete_provider_recordings()

    def test_nothing_is_queued_before_the_object_exists(self):
        rec = self._recording()
        self.assertTrue(rec.storage_pending)
        self.assertFalse(rec.provider_delete_pending)

    def test_verified_object_lets_the_carrier_copy_go(self):
        rec = self._recording()
        rec._migrate_to_s3(self.settings)
        self.assertEqual(rec.s3_checksum, hashlib.sha1(AUDIO).hexdigest())
        self.assertTrue(rec.provider_delete_pending)
        self.assertEqual(self.deleted, [])
        self.env['connect.recording']._cron_delete_provider_recordings()
        self.assertEqual(self.deleted, [rec.sid])
        self.assertTrue(rec.provider_deleted_at)

    def test_object_that_reads_back_different_keeps_the_carrier_copy(self):
        rec = self._recording()
        rec._migrate_to_s3(self.settings)
        self.stored[rec.s3_key] = AUDIO[:-1] + b'X'
        self._run_kept()
        self.assertEqual(self.deleted, [])
        self.assertIn('checksum', rec.provider_delete_error)

    def test_object_that_cannot_be_read_keeps_the_carrier_copy(self):
        rec = self._recording()
        rec._migrate_to_s3(self.settings)
        self.stored.clear()
        self._run_kept()
        self.assertEqual(self.deleted, [])
        self.assertFalse(rec.provider_deleted_at)
        self.assertTrue(rec.provider_delete_error)

    def test_audio_the_carrier_removed_leaves_the_storage_queue(self):
        Recording = type(self.env['connect.recording'])
        for removed in (False, True):
            rec = self._recording()
            with patch.object(Recording, '_fetch_media_to', side_effect=MediaGoneError('gone')), \
                    patch.object(Recording, '_removed_at_carrier', return_value=removed):
                rec.with_context(connect_storage_write=True).recording_attachment = False
                if removed:
                    rec._cron_store_recordings()
                else:
                    with self.assertLogs('odoo.addons.connect_s3.models.recording', 'ERROR'):
                        rec._cron_store_recordings()
            self.assertEqual(rec.storage_pending, not removed)
            self.assertEqual(bool(rec.storage_error), not removed)
            rec.unlink()

    def test_failed_upload_never_queues_a_delete(self):
        rec = self._recording()
        self.client.upload_fileobj.side_effect = ClientError(
            {'Error': {'Code': '500', 'Message': 'down'}}, 'PutObject')
        with self.assertRaises(ClientError):
            self._archive_and_delete(rec)
        self.assertFalse(rec.s3_key)
        self.assertFalse(rec.provider_delete_pending)
        self.assertEqual(self.deleted, [])

    def test_short_upload_never_queues_a_delete(self):
        rec = self._recording()
        self.client.head_object.side_effect = lambda Bucket, Key: {'ContentLength': 1}
        with self.assertRaisesRegex(ValueError, 'stored size'):
            self._archive_and_delete(rec)
        self.assertFalse(rec.provider_delete_pending)
        self.assertEqual(self.deleted, [])

    def test_saving_one_copy_goes_to_the_bucket_and_keeps_the_carrier_copy(self):
        self.env['connect.settings'].sudo().set_param('delete_provider_recording', False)
        rec = self._recording()
        rec.with_context(connect_storage_write=True).write({
            'recording_attachment': False, 'storage_pending': False, 'storage_attempts': 5, 'storage_error': 'away'})
        self.assertTrue(rec.can_save_copy)
        rec.with_user(new_test_user(
            self.env, login='copy_admin', groups='base.group_user,connect.group_admin')).action_save_copy()
        self.assertTrue(rec.storage_pending)
        self.assertFalse(rec.can_save_copy or rec.provider_delete_pending)
        with patch.object(type(rec), '_fetch_media_to', side_effect=lambda output: output.write(AUDIO)):
            rec._cron_store_recordings()
        self.assertEqual(self.stored[rec.s3_key], AUDIO)
        self.assertFalse(rec.can_save_copy or rec.storage_error)
        self.assertEqual(self.deleted, [])

    def test_a_copy_in_the_bucket_counts_after_the_storage_setting_changed(self):
        rec = self._recording()
        rec._migrate_to_s3(self.settings)
        rec.with_context(connect_storage_write=True).recording_attachment = False
        self.settings.recording_storage = 'odoo_filestore'
        rec._verify_kept_copy()
        self.stored[rec.s3_key] = AUDIO[:-1] + b'X'
        with self.assertRaisesRegex(ValueError, 'checksum'):
            rec._verify_kept_copy()

    def test_legacy_object_without_checksum_is_not_deleted(self):
        rec = self._recording()
        rec._migrate_to_s3(self.settings)
        rec.write({'s3_checksum': False})
        self._run_kept()
        self.assertEqual(self.deleted, [])
        self.assertIn('no checksum', rec.provider_delete_error)

    def test_setting_off_keeps_the_carrier_copy(self):
        self.env['connect.settings'].sudo().set_param('delete_provider_recording', False)
        rec = self._recording()
        rec._migrate_to_s3(self.settings)
        self.assertFalse(rec.provider_delete_pending)
        self.env['connect.recording']._cron_delete_provider_recordings()
        self.assertEqual(self.deleted, [])

    def test_redacted_copy_is_what_gets_archived_and_verified(self):
        rec = self._recording()
        redacted = AUDIO.replace(b'archived', b'\x00' * 8)
        rec.with_context(recording_redaction=True).write({
            'recording_attachment': base64.b64encode(redacted),
            'redaction_state': 'silenced',
        })
        with patch.object(type(rec), '_redaction_spans', autospec=True,
                          return_value=[(0, 10)]):
            self._archive_and_delete(rec)
        self.assertEqual(self.stored[rec.s3_key], redacted)
        self.assertEqual(rec.s3_checksum, hashlib.sha1(redacted).hexdigest())
        self.assertEqual(self.deleted, [rec.sid])
