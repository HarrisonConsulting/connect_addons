# -*- coding: utf-8 -*-
import base64
import hashlib
import io
import logging
import mimetypes

from botocore.exceptions import BotoCoreError, ClientError
from odoo import _, api, fields, models
from odoo.exceptions import UserError

from odoo.addons.connect.models.media_fetch import normalize_content_type, safe_content_type
from odoo.addons.connect.tools.job import write_result

from .recording import _DigestWriter, delete_s3_objects

logger = logging.getLogger(__name__)
S3_MEDIA_KEY_PREFIX = 'connect/messages'


class MessageMedia(models.Model):
    _inherit = 'connect.message.media'

    s3_key = fields.Char(
        string='S3 Key', readonly=True, copy=False,
        help='Where the archived copy of this media is stored in S3.',
    )
    s3_checksum = fields.Char(
        string='S3 Checksum', readonly=True, copy=False,
        help='SHA-1 of the bytes uploaded to S3. The carrier copy is deleted only '
             'after the object reads back with this checksum.',
    )

    def _s3_settings(self):
        return self.env['connect.settings'].sudo().search([], limit=1)

    def _s3_object_key(self, content_type):
        self.ensure_one()
        extension = mimetypes.guess_extension(content_type or '') or ''
        return '{}/{}/{}{}'.format(S3_MEDIA_KEY_PREFIX, self.env.cr.dbname, self.id, extension)

    def _archive_mode(self):
        if self._s3_settings().recording_storage == 's3':
            return 's3'
        return super()._archive_mode()

    def _archive_queueable(self):
        self.ensure_one()
        if self._archive_mode() == 's3':
            return True
        return super()._archive_queueable()

    def _serves_s3_copy(self):
        """True when the S3 object is the copy served: it is the configured archive or the only one left.

        Either archive stays readable after the storage setting changes, so a
        switch in either direction keeps serving the copy that exists.
        """
        self.ensure_one()
        return bool(self.s3_key) and (self._archive_mode() == 's3' or not self.content)

    def _archive_available(self):
        self.ensure_one()
        return bool(self.s3_key) or super()._archive_available()

    def _ingest_archive_copy(self):
        """Upload the retained or carrier bytes to S3 and keep the checksum the read-back must match.

        An existing archive is never fetched again, and a copy the carrier has
        deleted is never requested from it.
        """
        self.ensure_one()
        if self._archive_mode() != 's3':
            return super()._ingest_archive_copy()
        if self.s3_key:
            return False
        if self.content:
            content = base64.b64decode(self.content)
            content_type = self.content_type
        elif self.provider_deleted_at or not self.media_url:
            return False
        else:
            content, content_type = self._fetch_carrier_bytes()
        content_type = safe_content_type(self.content_type or content_type)
        extension = mimetypes.guess_extension(content_type) or ''
        key = self._s3_object_key(content_type)
        settings = self._s3_settings()
        settings.get_s3_client().upload_fileobj(
            io.BytesIO(content), settings.s3_bucket, key,
            ExtraArgs={'ContentType': content_type or 'application/octet-stream'})
        if not write_result(self.env, lambda: self.exists() and self.write({
            'content_type': content_type,
            's3_key': key,
            's3_checksum': hashlib.sha1(content).hexdigest(),
            'filename': self.filename or 'media-{}{}'.format(self.id, extension),
        })):
            # The media was deleted during the upload.
            delete_s3_objects(settings.get_s3_client, settings.s3_bucket, [key])
            return False
        return True

    def _verify_archive_copy(self):
        """Read the S3 object back and match the checksum taken at upload."""
        self.ensure_one()
        if not self._serves_s3_copy():
            return super()._verify_archive_copy()
        if not (self.s3_key and self.s3_checksum):
            raise ValueError('The S3 copy has no checksum to verify against')
        settings = self._s3_settings()
        reader = _DigestWriter()
        settings.get_s3_client().download_fileobj(settings.s3_bucket, self.s3_key, reader)
        if not reader.size:
            raise ValueError('The S3 copy reads back empty')
        if reader.hexdigest() != self.s3_checksum:
            raise ValueError('The S3 copy does not match its checksum')

    def _read_archive_copy(self):
        self.ensure_one()
        if not self._serves_s3_copy():
            return super()._read_archive_copy()
        settings = self._s3_settings()
        buffer = io.BytesIO()
        try:
            settings.get_s3_client().download_fileobj(settings.s3_bucket, self.s3_key, buffer)
        except (ClientError, BotoCoreError) as error:
            raise UserError(_('This media is not available.')) from error
        return buffer.getvalue(), normalize_content_type(self.content_type)

    def unlink(self):
        """Delete the S3 objects once the transaction commits, so a rollback keeps them."""
        keys = [key for key in self.mapped('s3_key') if key]
        result = super().unlink()
        if keys:
            settings = self._s3_settings()
            bucket = settings.s3_bucket
            client_factory = settings.get_s3_client
            self.env.cr.postcommit.add(lambda: delete_s3_objects(client_factory, bucket, keys))
        return result
