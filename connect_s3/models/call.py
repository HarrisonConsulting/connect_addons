# -*- coding: utf-8 -*-
import logging
from io import BytesIO
from botocore.exceptions import BotoCoreError, ClientError
from odoo import fields, models
from odoo.addons.connect.models.carrier_copy import redact_urls
from odoo.addons.connect.models.media_fetch import sniffed_audio_type
from odoo.addons.connect.tools.job import write_result

from .recording import delete_s3_objects

logger = logging.getLogger(__name__)

S3_VOICEMAIL_PREFIX = 'connect/voicemails'


class Call(models.Model):
    _inherit = 'connect.call'

    voicemail_s3_key = fields.Char(string='Voicemail S3 Key', readonly=True, copy=False,
        help='Object key of the voicemail in the S3 bucket.')

    def _voicemail_s3_object_key(self):
        self.ensure_one()
        sid = self.voicemail_sid or str(self.id)
        return '{}/{}/{}.mp3'.format(S3_VOICEMAIL_PREFIX, self.env.cr.dbname, sid)

    def _unstored_voicemail_vals(self):
        return {**super()._unstored_voicemail_vals(), 'voicemail_s3_key': False}

    def _store_voicemail_as_attachment(self):
        """Upload voicemail to S3 when recording_storage == 's3'."""
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        if settings.recording_storage != 's3':
            return super()._store_voicemail_as_attachment()
        if not self:
            return
        self.ensure_one()
        if not self.voicemail_url or self.voicemail_recording_id:
            return
        s3 = settings.get_s3_client()
        bucket = settings.s3_bucket
        key = self._voicemail_s3_object_key()
        url, state = self.voicemail_url, self._voicemail_card_state()
        # Retry fallback: a previous attempt may have uploaded to S3 before
        # its transaction failed — HTTP side effects don't roll back. If the
        # object is already there, adopt it instead of downloading again.
        if state != 'none':
            # An object left by an attempt that failed may be unsilenced.
            self._drop_unnamed_object(settings, key)
        elif settings._s3_object_verified(s3, bucket, key):
            self._keep_uploaded_voicemail(settings, key, url, state)
            return
        audio = self._fetch_voicemail_audio()
        if not audio:
            return
        try:
            self._upload_voicemail(settings, s3, key, audio)
        except (ClientError, BotoCoreError, ValueError) as e:
            logger.error('S3 upload failed for voicemail %s, falling back to attachment: %s',
                         self.id, redact_urls(str(e)))
            return super()._store_voicemail_as_attachment()
        self._keep_uploaded_voicemail(settings, key, url, state)

    def _keep_uploaded_voicemail(self, settings, key, url, state):
        """Name the object on the call, or delete it when its audio may not be kept."""
        if self._write_voicemail_copy(url, {'voicemail_s3_key': key}, state):
            logger.info('Voicemail of call %s is in S3', self.id)
        else:
            self._drop_unnamed_object(settings, key)

    def _drop_unnamed_object(self, settings, key):
        if not self.exists() or self.voicemail_s3_key != key:
            delete_s3_objects(settings.get_s3_client, settings.s3_bucket, [key])

    def _upload_voicemail(self, settings, s3, key, audio):
        """Upload the audio and raise unless the object is there afterwards."""
        s3.upload_fileobj(BytesIO(audio), settings.s3_bucket, key,
                          ExtraArgs={'ContentType': sniffed_audio_type(audio) or 'audio/mpeg'})
        if not settings._s3_object_verified(s3, settings.s3_bucket, key):
            raise ValueError('S3 verify failed after upload for voicemail call {}'.format(self.id))

    def _overwrite_voicemail_copy(self, audio):
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        if self.voicemail_s3_key:
            if not settings.s3_bucket:
                raise ValueError('No bucket is set, so the S3 copy of the voicemail is not silenced')
            self._upload_voicemail(settings, settings.get_s3_client(), self.voicemail_s3_key, audio)
        super()._overwrite_voicemail_copy(audio)

    def _voicemail_stored(self):
        return bool(self.voicemail_s3_key) or super()._voicemail_stored()

    def _own_voicemail_audio(self):
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        if self.voicemail_s3_key and settings.recording_storage == 's3':
            stream = BytesIO()
            try:
                settings.get_s3_client().download_fileobj(settings.s3_bucket, self.voicemail_s3_key, stream)
                return stream.getvalue()
            except (ClientError, BotoCoreError) as error:
                logger.warning('S3 read failed for voicemail %s, trying another copy: %s',
                               self.id, type(error).__name__)
        return super()._own_voicemail_audio()

    def _download_voicemail_audio(self):
        """Serve the S3 copy when one exists.

        Checks object presence by computed key (not just voicemail_s3_key):
        a failed webhook transaction can leave the object in S3 with no key
        on the record — self-heal the key when that happens. Falls back to
        the core implementation (attachment / provider URL) otherwise.
        """
        self.ensure_one()
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        if self.voicemail_recording_id or settings.recording_storage != 's3':
            return super()._download_voicemail_audio()
        s3 = settings.get_s3_client()
        bucket = settings.s3_bucket
        key = self.voicemail_s3_key or self._voicemail_s3_object_key()
        if not self.voicemail_s3_key and self._voicemail_card_state() != 'none':
            return super()._download_voicemail_audio()
        if not settings._s3_object_verified(s3, bucket, key):
            return super()._download_voicemail_audio()
        if not self.voicemail_s3_key:
            write_result(self.env, lambda: self.write({'voicemail_s3_key': key}))
            logger.info('Voicemail S3 key self-healed for call %s: %s', self.id, key)
        from tempfile import NamedTemporaryFile
        with NamedTemporaryFile(delete=False, suffix='.mp3') as f:
            s3.download_fileobj(bucket, key, f)
            return f.name

    def _get_voicemail_listen_url(self):
        """Return a presigned S3 URL when voicemail is stored in S3."""
        if not self.voicemail_s3_key:
            return super()._get_voicemail_listen_url()
        self.ensure_one()
        try:
            settings = self.env['connect.settings'].sudo().search([], limit=1)
            s3 = settings.get_s3_client()
            return s3.generate_presigned_url(
                'get_object',
                Params={'Bucket': settings.s3_bucket, 'Key': self.voicemail_s3_key},
                ExpiresIn=604800,  # 7 days for email links
            )
        except Exception as e:
            logger.error('S3 presigned URL error for voicemail email %s: %s', self.id, e)
            return super()._get_voicemail_listen_url()

    def _get_voicemail_widget(self):
        """Render widget with presigned S3 URL when voicemail_s3_key is set, else the core player."""
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        if settings.recording_storage != 's3':
            return super()._get_voicemail_widget()
        for rec in self:
            if not rec.voicemail_s3_key:
                super(Call, rec)._get_voicemail_widget()
                continue
            try:
                s3 = settings.get_s3_client()
                url = s3.generate_presigned_url(
                    'get_object',
                    Params={'Bucket': settings.s3_bucket, 'Key': rec.voicemail_s3_key},
                    ExpiresIn=28800,  # 8 hours for in-app playback
                )
                rec.voicemail_widget = (
                    '<audio id="sound_file" preload="auto" controls="controls">'
                    '<source src="{}"/></audio>'.format(url)
                )
            except Exception as e:
                logger.error('S3 presigned URL error for voicemail widget %s: %s', rec.id, e)
                super(Call, rec)._get_voicemail_widget()

    def _migrate_voicemail_to_s3(self, settings):
        """Migrate a single voicemail to S3 from Twilio or local filestore."""
        self.ensure_one()
        s3 = settings.get_s3_client()
        key = self._voicemail_s3_object_key()

        url, state = self.voicemail_url, self._voicemail_card_state()
        if state in ('pending', 'failed'):
            return
        # A file kept before card data was silenced is not moved.
        audio = (state == 'none' and self.voicemail_attachment_id.sudo().raw) or self._fetch_voicemail_audio()
        if not audio:
            return
        self._upload_voicemail(settings, s3, key, audio)
        # The local attachment stays beside the S3 copy.
        self._keep_uploaded_voicemail(settings, key, url, state)
