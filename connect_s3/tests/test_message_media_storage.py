# -*- coding: utf-8 -*-
"""Message media is archived in S3 and the carrier copy goes only after a verified read-back."""
import hashlib
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

IMAGE = b'\x89PNG\r\n\x1a\n s3-archived-image'


@tagged('post_install', '-at_install')
class TestS3MessageMedia(TransactionCase):

    def setUp(self):
        super().setUp()
        self.settings = self.env['connect.settings'].search([], limit=1) \
            or self.env['connect.settings'].create({})
        self.settings.write({'recording_storage': 's3', 's3_bucket': 'test-media'})
        self.stored = {}
        self.client = MagicMock()
        self.client.upload_fileobj.side_effect = self._upload
        self.client.download_fileobj.side_effect = self._download
        self.startPatcher(patch.object(
            type(self.settings), 'get_s3_client', return_value=self.client))
        MessageMedia = type(self.env['connect.message.media'])
        self.startPatcher(patch.object(
            MessageMedia, '_fetch_carrier_bytes', autospec=True,
            return_value=(IMAGE, 'image/png')))
        self.message = self.env['connect.message'].sudo().create({
            'message_sid': 'SMs3media0001',
            'from_number': '+15550100001',
            'to_number': '+15550100002',
            'message_type': 'mms',
            'body': 'photo',
        })
        self.media = self.env['connect.message.media'].sudo().create({
            'message_id': self.message.id,
            'media_url': 'https://carrier.test/media/1',
            'content_type': 'image/png',
        })

    def _upload(self, media, bucket, key, ExtraArgs=None):
        self.stored[key] = media.read()

    def _download(self, bucket, key, output):
        output.write(self.stored[key])

    def test_archive_uploads_and_records_the_checksum(self):
        self.assertTrue(self.media._ingest_archive_copy())
        self.assertEqual(self.media.s3_checksum, hashlib.sha1(IMAGE).hexdigest())
        self.assertEqual(self.stored[self.media.s3_key], IMAGE)
        self.assertFalse(self.media.content)

    def test_verify_passes_on_a_matching_object_and_fails_on_a_changed_one(self):
        self.media._ingest_archive_copy()
        self.media._verify_archive_copy()
        self.stored[self.media.s3_key] = b'tampered'
        with self.assertRaises(ValueError):
            self.media._verify_archive_copy()

    def test_media_bytes_reads_the_s3_copy(self):
        content, content_type = self.media._media_bytes()
        self.assertEqual(content, IMAGE)
        self.assertEqual(content_type, 'image/png')
        self.assertTrue(self.media.s3_key)

    def test_unlinking_the_message_removes_the_s3_object_after_commit(self):
        self.media._ingest_archive_copy()
        key = self.media.s3_key
        self.message.unlink()
        self.client.delete_object.assert_not_called()
        self.env.cr.postcommit.run()
        self.client.delete_object.assert_called_once_with(Bucket='test-media', Key=key)

    def test_rolled_back_unlink_keeps_the_s3_object(self):
        self.media._ingest_archive_copy()
        key = self.media.s3_key
        self.env.cr.commit()
        self.message.unlink()
        self.env.cr.rollback()
        self.env.cr.postcommit.run()
        self.client.delete_object.assert_not_called()
        self.assertIn(key, self.stored)

    def test_unlink_without_permission_leaves_the_object(self):
        self.media._ingest_archive_copy()
        user = self.env['res.users'].create({
            'name': 'Plain', 'login': 'plain.s3.media',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id])]})
        with self.assertRaises(Exception):
            self.message.with_user(user).unlink()
        self.env.cr.postcommit.run()
        self.client.delete_object.assert_not_called()

    def test_s3_ingest_stores_safe_type_and_filename(self):
        self.media.content_type = 'text/html'
        self.media._ingest_archive_copy()
        self.assertNotEqual(self.media.content_type, 'text/html')
        self.assertTrue(self.media.filename)

    def test_filestore_mode_serves_an_s3_only_copy_without_the_carrier(self):
        self.media._ingest_archive_copy()
        self.settings.recording_storage = 'odoo_filestore'
        self.media.provider_deleted_at = fields.Datetime.now()
        fetch = type(self.env['connect.message.media'])._fetch_carrier_bytes
        fetch.reset_mock()
        content, _type = self.media._media_bytes()
        self.assertEqual(content, IMAGE)
        self.assertFalse(self.media._ingest_archive_copy())
        fetch.assert_not_called()

    def test_s3_mode_serves_a_filestore_copy_without_the_carrier(self):
        self.settings.recording_storage = 'odoo_filestore'
        self.media._ingest_archive_copy()
        self.assertTrue(self.media.content)
        self.settings.recording_storage = 's3'
        self.media.provider_deleted_at = fields.Datetime.now()
        fetch = type(self.env['connect.message.media'])._fetch_carrier_bytes
        fetch.reset_mock()
        content, _type = self.media._media_bytes()
        self.assertEqual(content, IMAGE)
        fetch.assert_not_called()

    def test_carrier_deleted_row_without_a_copy_never_refetches(self):
        self.media.provider_deleted_at = fields.Datetime.now()
        fetch = type(self.env['connect.message.media'])._fetch_carrier_bytes
        fetch.reset_mock()
        with self.assertRaises(UserError):
            self.media._media_bytes()
        fetch.assert_not_called()

    def test_carrier_delete_follows_a_verified_read_back(self):
        order = []
        Media = type(self.env['connect.message.media'])
        self.media._ingest_archive_copy()
        with patch.object(Media, '_verify_archive_copy', autospec=True,
                          side_effect=lambda rec: order.append('verify')), \
                patch.object(Media, '_provider_owns_copy', autospec=True, return_value=True), \
                patch.object(Media, '_provider_delete_enabled', autospec=True, return_value=True), \
                patch.object(Media, '_provider_delete_copy', autospec=True,
                             side_effect=lambda rec: order.append('delete') or True):
            self.media._delete_at_provider()
        self.assertEqual(order, ['verify', 'delete'])

    def test_failed_verify_blocks_the_carrier_delete(self):
        Media = type(self.env['connect.message.media'])
        self.media._ingest_archive_copy()
        self.stored[self.media.s3_key] = b'tampered'
        with patch.object(Media, '_provider_owns_copy', autospec=True, return_value=True), \
                patch.object(Media, '_provider_delete_enabled', autospec=True, return_value=True), \
                patch.object(Media, '_provider_delete_copy', autospec=True,
                             return_value=True) as delete:
            with self.assertRaises(ValueError):
                self.media._delete_at_provider()
        delete.assert_not_called()
        self.assertFalse(self.media.provider_deleted_at)
