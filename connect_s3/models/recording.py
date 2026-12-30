# -*- coding: utf-8 -*-
import base64
import hashlib
import io
import logging
import mimetypes
import os
from datetime import timedelta

from botocore.exceptions import BotoCoreError, ClientError, HTTPClientError
from botocore.exceptions import ConnectionError as BotoConnectionError
from odoo import _, api, fields, models
from odoo.addons.connect.models.carrier_copy import redact_urls
from odoo.addons.connect.models.media_fetch import MediaGoneError, audio_content_type, sniffed_audio_type
from odoo.addons.connect.tools.cron import wake_cron
from odoo.addons.connect.tools.job import job_transaction, run_item, write_result
from odoo.exceptions import AccessError

logger = logging.getLogger(__name__)
S3_KEY_PREFIX = 'connect/recordings'
# Failed archive attempts before the storage cron stops retrying on its own.
# The retry action starts the count again.
STORAGE_ATTEMPTS = 5


class Recording(models.Model):
    _inherit = 'connect.recording'

    s3_key = fields.Char(string='S3 Key', readonly=True, copy=False,
        help='Object key of the recording in the S3 bucket.')
    storage_pending = fields.Boolean(
        copy=False, help='The storage cron still needs to archive this recording.')
    storage_error = fields.Char(
        readonly=True, copy=False, help='Last archival failure; provider media is retained.')
    storage_attempts = fields.Integer(
        readonly=True, copy=False,
        help='Failed archive attempts since the last retry. The storage cron stops '
             'retrying after the fifth.')
    s3_checksum = fields.Char(
        string='S3 Checksum', readonly=True, copy=False,
        help='SHA-1 of the bytes uploaded to S3. The carrier copy is deleted only '
             'after the object reads back with this checksum.')

    @api.model
    def _is_transient_error(self, error):
        if isinstance(error, (BotoConnectionError, HTTPClientError)):
            return True
        if isinstance(error, ClientError):
            return error.response.get('ResponseMetadata', {}).get('HTTPStatusCode', 0) >= 500
        return super()._is_transient_error(error)

    def _s3_object_key(self):
        self.ensure_one()
        suffix = os.path.splitext(self.recording_filename or '')[1] or '.wav'
        return '{}/{}/{}{}'.format(S3_KEY_PREFIX, self.env.cr.dbname, self.sid or self.id, suffix)

    def _queue_storage(self):
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        if settings.recording_storage == 's3':
            todo = self.filtered(lambda rec: not rec.s3_key and rec.status == 'completed'
                                 and (rec.media_url or rec.recording_attachment))
            if todo:
                todo.with_context(connect_storage_write=True).write({'storage_pending': True})
                wake_cron(self.env, 'connect_s3.cron_store_recordings', todo._settled_at())

    def action_retry_storage(self):
        if not self.env.user.has_group('connect.group_admin'):
            raise AccessError(_('Only Connect administrators can retry recording archival.'))
        self.sudo().with_context(connect_storage_write=True).write({
            'storage_attempts': 0, 'storage_error': False})
        self._queue_storage()

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._queue_storage()
        return records

    def write(self, vals):
        result = super().write(vals)
        if not self.env.context.get('connect_storage_write'):
            if 'recording_attachment' in vals and not self.env.context.get('recording_redaction'):
                self.filtered('s3_key')._refresh_s3_copy()
            if {'status', 'media_url', 'recording_attachment'}.intersection(vals):
                self._queue_storage()
            if vals.get('call') and any(self.mapped('storage_pending')):
                wake_cron(self.env, 'connect_s3.cron_store_recordings')
        return result

    def _refresh_kept_copies(self):
        super()._refresh_kept_copies()
        self.filtered('s3_key')._refresh_s3_copy()

    def _refresh_s3_copy(self):
        """Overwrite each S3 object with the attachment now stored on its recording.

        The playback route prefers the S3 copy, so an attachment rewritten
        after the upload (a silenced copy) reaches S3 under the same key.
        A missing bucket leaves nothing to overwrite. A failed upload keeps
        the key and flags the recording for the storage cron; the checksum
        still names the older bytes, so the copy reads as behind the
        attachment until an upload succeeds.
        """
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        client = None
        for rec in self:
            content = base64.b64decode(rec.recording_attachment or b'')
            digest = hashlib.sha1(content).hexdigest()
            if not content or digest == rec.s3_checksum:
                continue
            if not settings.s3_bucket:
                continue
            key = rec.s3_key
            try:
                if client is None:
                    client = settings.get_s3_client()
                _put_object(client, settings.s3_bucket, key, io.BytesIO(content), len(content))
                values = {'s3_checksum': digest, 'storage_error': False}
            except (ClientError, BotoCoreError, ValueError) as error:
                logger.warning('S3 refresh failed for recording %s; refreshing again later', rec.id)
                values = {'storage_pending': True, 'storage_error': type(error).__name__}
            if not write_result(self.env, lambda: rec.exists() and rec.with_context(
                    connect_storage_write=True).write(values)):
                # The recording went away during the upload.
                delete_s3_objects(settings.get_s3_client, settings.s3_bucket, [key])

    def _fetch_media_to(self, temp_file):
        """All media consumers share NG's provider/storage download seam."""
        self.ensure_one()
        if self.s3_key:
            settings = self.env['connect.settings'].sudo().search([], limit=1)
            try:
                settings.get_s3_client().download_fileobj(
                    settings.s3_bucket, self.s3_key, temp_file)
                return
            except (ClientError, BotoCoreError):
                temp_file.seek(0)
                temp_file.truncate()
                if not (self.media_url or self.recording_attachment):
                    raise
                logger.warning('S3 read failed for recording %s; trying retained source', self.id)
        return super()._fetch_media_to(temp_file)

    def _archive_available(self):
        self.ensure_one()
        return bool(self.s3_key) or super()._archive_available()

    def _redaction_copies_current(self):
        """True when the S3 object carries the attachment's bytes as well."""
        self.ensure_one()
        if not super()._redaction_copies_current():
            return False
        if not (self.s3_key and self.recording_attachment):
            return True
        return self.s3_checksum == hashlib.sha1(
            base64.b64decode(self.recording_attachment)).hexdigest()

    def _migrate_to_s3(self, settings):
        """Archive the source bytes, then queue the carrier delete.

        Archiving never waits for silencing. The redaction cron overwrites the
        object under the same key once the stretches are silenced, and the
        carrier delete waits for that (connect._cron_delete_provider_recordings).
        An archived recording whose object is behind its attachment is refreshed
        here, and counts as a storage failure when it stays behind.
        """
        self.ensure_one()
        if self.s3_key:
            self._require_current_s3_copy()
            return
        address = self.media_url
        path = self._download_recording_audio()
        try:
            size = os.path.getsize(path)
            if not size:
                raise ValueError('Recording download was empty')
            key = self._s3_object_key()
            client = settings.get_s3_client()
            digest = hashlib.sha1()
            with open(path, 'rb') as media:
                for chunk in iter(lambda: media.read(1024 * 1024), b''):
                    digest.update(chunk)
            try:
                with open(path, 'rb') as media:
                    _put_object(client, settings.s3_bucket, key, media, size)
            except (ClientError, BotoCoreError, ValueError):
                with open(path, 'rb') as media:
                    content = base64.b64encode(media.read())

                def keep():
                    if self.exists() and self._takes_audio() and not self.recording_attachment:
                        self.with_context(connect_storage_write=True).write({
                            'recording_attachment': content,
                            'recording_filename': os.path.basename(path),
                        })
                        self._audio_copied(address)

                write_result(self.env, keep)
                raise
        finally:
            os.unlink(path)

        def store():
            if not self.exists() or not self._takes_audio():
                return False
            self.with_context(connect_storage_write=True).write({
                's3_key': key, 's3_checksum': digest.hexdigest(),
                'storage_pending': False, 'storage_error': False, 'storage_attempts': 0,
            })
            self._audio_copied(address)
            self._queue_provider_delete()
            return True

        if not write_result(self.env, store):
            # The recording was deleted or withheld during the upload.
            delete_s3_objects(settings.get_s3_client, settings.s3_bucket, [key])
            return
        # Audio silenced during the upload replaces the bytes just stored.
        self._require_current_s3_copy()

    def _require_current_s3_copy(self):
        self._refresh_s3_copy()
        if self.recording_attachment and self.s3_checksum != hashlib.sha1(
                base64.b64decode(self.recording_attachment)).hexdigest():
            raise ValueError('The S3 copy is behind the kept copy')

    def _archive_mode(self):
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        if settings.recording_storage == 's3':
            return 's3'
        return super()._archive_mode()

    def _archive_queueable(self):
        self.ensure_one()
        if self._archive_mode() == 's3':
            return bool(self.s3_key)
        return super()._archive_queueable()

    def _verify_archive_copy(self):
        """Read the S3 object back and match the checksum taken at upload."""
        self.ensure_one()
        if self._archive_mode() != 's3':
            return super()._verify_archive_copy()
        self._verify_s3_copy()

    def _verify_kept_copy(self):
        if self.s3_key:
            try:
                return self._verify_s3_copy()
            except (ClientError, BotoCoreError, ValueError):
                if not self.recording_attachment:
                    raise
        return super()._verify_kept_copy()

    def _verify_s3_copy(self):
        if not (self.s3_key and self.s3_checksum):
            raise ValueError('The S3 copy has no checksum to verify against')
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        reader = _DigestWriter()
        settings.get_s3_client().download_fileobj(settings.s3_bucket, self.s3_key, reader)
        if not reader.size:
            raise ValueError('The S3 copy reads back empty')
        if reader.hexdigest() != self.s3_checksum:
            raise ValueError('The S3 copy does not match its checksum')

    @api.depends('s3_key', 'storage_pending')
    def _compute_can_save_copy(self):
        super()._compute_can_save_copy()

    def _request_archive_copy(self):
        if self._archive_mode() != 's3':
            return super()._request_archive_copy()
        self.action_retry_storage()

    def _archive_progress(self):
        waiting, error = super()._archive_progress()
        return waiting or self.storage_pending, error or self.storage_error or ''

    def _leave_archive_queue(self):
        super()._leave_archive_queue()
        self.with_context(connect_storage_write=True).write({'storage_pending': False, 'storage_error': False})

    def _store_pending(self, settings):
        try:
            self._migrate_to_s3(settings)
        except MediaGoneError:
            if not self._removed_at_carrier():
                raise
            write_result(self.env, self._note_removed_at_carrier)
            return

        def store():
            if self.exists() and self.storage_pending:
                self.storage_pending = False

        write_result(self.env, store)

    def _storage_raised(self, error):
        logger.error('Recording archival failed for recording %s', self.id, exc_info=error)
        if not self.exists() or not self.storage_pending:
            return
        attempts = self.storage_attempts + 1
        self.write({
            'storage_attempts': attempts,
            'storage_pending': attempts < STORAGE_ATTEMPTS,
            'storage_error': redact_urls(str(error) or type(error).__name__)[:250],
        })

    @api.model
    def _cron_store_recordings(self, limit=20):
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        if settings.recording_storage != 's3':
            return
        pending = self.search([('storage_pending', '=', True)],
                              order='storage_attempts, id', limit=limit)
        out_of_time = False
        with job_transaction(self.env):
            for rec in pending:
                run_item(self.env, lambda: rec._store_pending(settings), rec._storage_raised)
                if not self.env['ir.cron']._commit_progress(1):
                    out_of_time = True
                    break
        if out_of_time or len(pending) == limit:
            wake_cron(self.env, 'connect_s3.cron_store_recordings',
                      fields.Datetime.now() + timedelta(minutes=1))

    def _get_media_src(self, proxy_recordings):
        self.ensure_one()
        if self.s3_key:
            settings = self.env['connect.settings'].sudo().search([], limit=1)
            # Neutralized database copies retain object keys but clear S3 settings.
            # Resolve retained media without constructing a production storage client.
            if not settings or settings.recording_storage != 's3' or not settings.s3_bucket:
                return super()._get_media_src(proxy_recordings)
            try:
                return settings.get_s3_client().generate_presigned_url(
                    'get_object', Params={'Bucket': settings.s3_bucket, 'Key': self.s3_key},
                    ExpiresIn=28800)
            except (ClientError, BotoCoreError, ValueError):
                logger.warning('S3 playback URL failed for recording %s; trying retained source', self.id)
        return super()._get_media_src(proxy_recordings)

    def unlink(self):
        """Delete the S3 objects once the transaction commits, so a rollback keeps them."""
        keys = [key for key in self.mapped('s3_key') if key]
        result = super().unlink()
        if keys:
            self._delete_objects_after_commit(keys)
        return result

    def _delete_objects_after_commit(self, keys):
        """Delete the S3 objects once the transaction commits, so a rollback keeps them."""
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        bucket = settings.s3_bucket
        client_factory = settings.get_s3_client
        self.env.cr.postcommit.add(lambda: delete_s3_objects(client_factory, bucket, keys))


def _put_object(client, bucket, key, media, size):
    """Upload the open file under key and check the stored size. Raises ValueError on a mismatch."""
    signature = media.read(12)
    media.seek(0)
    mimetype = sniffed_audio_type(signature) or audio_content_type(mimetypes.guess_type(key)[0])
    client.upload_fileobj(media, bucket, key, ExtraArgs={'ContentType': mimetype})
    if client.head_object(Bucket=bucket, Key=key).get('ContentLength') != size:
        raise ValueError('S3 stored size differs from downloaded recording')


def delete_s3_objects(client_factory, bucket, keys):
    """Delete each key, logging a failure without stopping the rest."""
    try:
        client = client_factory()
    except Exception:
        logger.exception('S3 cleanup failed: no client')
        return
    for key in keys:
        try:
            client.delete_object(Bucket=bucket, Key=key)
        except Exception:
            logger.exception('S3 cleanup failed for one deleted object')


class _DigestWriter:
    """A write-only file object that keeps the SHA-1 and size of what it is given."""

    def __init__(self):
        self._digest = hashlib.sha1()
        self.size = 0

    def write(self, data):
        self._digest.update(data)
        self.size += len(data)
        return len(data)

    def hexdigest(self):
        return self._digest.hexdigest()
