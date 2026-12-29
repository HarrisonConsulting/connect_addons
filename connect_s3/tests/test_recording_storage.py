import base64
import hashlib
import wave
from io import BytesIO
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError
from odoo.addons.connect.models.recording import silence_wav_spans
from odoo.addons.connect_s3.models.recording import STORAGE_ATTEMPTS, _put_object
from odoo.tests import HttpCase, TransactionCase, tagged


def _wav(sample=b'\x10\x20'):
    buffer = BytesIO()
    with wave.open(buffer, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(sample * 8000)
    return buffer.getvalue()


@tagged('post_install', '-at_install')
class TestNgRecordingStorage(TransactionCase):
    def setUp(self):
        super().setUp()
        self.settings = self.env['connect.settings'].search([], limit=1)
        if not self.settings:
            self.settings = self.env['connect.settings'].create({})
        self.settings.write({
            'recording_storage': 's3', 's3_bucket': 'test-recordings', 'redaction_fill': 'silence'})
        self.startPatcher(patch.object(
            type(self.env['ir.cron']), '_commit_progress', autospec=True, return_value=60.0))

    def _recording(self, **values):
        values.setdefault('recording_attachment', base64.b64encode(b'RIFFtestaudio'))
        values.setdefault('status', 'completed')
        return self.env['connect.recording'].with_context(skip_transcription=True).create(values)

    def test_a_queued_recording_wakes_the_storage_cron(self):
        cron = self.env.ref('connect_s3.cron_store_recordings').sudo()
        cron.active = True
        Trigger = self.env['ir.cron.trigger'].sudo()
        before = Trigger.search([('cron_id', '=', cron.id)])
        self._recording()
        self.assertTrue(Trigger.search([('cron_id', '=', cron.id)]) - before)

    def test_create_queues_storage_without_network(self):
        with patch.object(type(self.settings), 'get_s3_client') as client:
            recording = self._recording()
        client.assert_not_called()
        self.assertTrue(recording.storage_pending)

    def test_archive_verifies_bytes_and_is_idempotent(self):
        recording = self._recording()
        client = MagicMock()
        client.head_object.return_value = {'ContentLength': 13}
        with patch.object(type(self.settings), 'get_s3_client', return_value=client):
            recording._migrate_to_s3(self.settings)
            recording._migrate_to_s3(self.settings)
        self.assertTrue(recording.s3_key)
        self.assertFalse(recording.storage_pending)
        client.upload_fileobj.assert_called_once()
        client.head_object.assert_called_once()

    def test_verification_failure_keeps_local_audio_and_provider_source(self):
        recording = self._recording(media_url='https://api.twilio.com/recording.wav')
        client = MagicMock()
        client.head_object.return_value = {'ContentLength': 0}
        with patch.object(type(self.settings), 'get_s3_client', return_value=client):
            with self.assertRaisesRegex(ValueError, 'stored size'):
                recording._migrate_to_s3(self.settings)
        self.assertFalse(recording.s3_key)
        self.assertEqual(base64.b64decode(recording.recording_attachment), b'RIFFtestaudio')
        self.assertTrue(recording.media_url)
        client.delete_object.assert_not_called()

    def test_partial_s3_read_does_not_prefix_fallback(self):
        recording = self._recording(s3_key='existing.wav')
        client = MagicMock()

        def interrupted(bucket, key, output):
            output.write(b'partial')
            raise ClientError({'Error': {'Code': '503', 'Message': 'unavailable'}}, 'GetObject')

        client.download_fileobj.side_effect = interrupted
        with patch.object(type(self.settings), 'get_s3_client', return_value=client):
            output = BytesIO()
            recording._fetch_media_to(output)
        self.assertEqual(output.getvalue(), b'RIFFtestaudio')

    def _archive_with_capture(self, recording):
        """Archive the recording through a client that remembers every object it was given."""
        uploads = []

        def upload(media, bucket, key, ExtraArgs=None):
            uploads.append((key, media.read()))

        client = MagicMock()
        client.upload_fileobj.side_effect = upload
        client.head_object.side_effect = lambda **_: {'ContentLength': len(uploads[-1][1])}
        with patch.object(type(self.settings), 'get_s3_client', return_value=client):
            recording._migrate_to_s3(self.settings)
        return client, uploads

    def _spans(self, spans=((0, 500),)):
        return patch.object(type(self.env['connect.recording']), '_redaction_spans',
                            autospec=True, return_value=list(spans))

    def _s3_client(self, uploads):
        """A client that stores uploads and serves the latest object back."""
        client = MagicMock()
        client.upload_fileobj.side_effect = (
            lambda media, bucket, key, ExtraArgs=None: uploads.append((key, media.read())))
        client.head_object.side_effect = lambda **_: {'ContentLength': len(uploads[-1][1])}
        client.download_fileobj.side_effect = (
            lambda bucket, key, output: output.write(uploads[-1][1]))
        return client

    def test_redaction_after_upload_overwrites_the_s3_object(self):
        original = _wav()
        recording = self._recording(recording_attachment=base64.b64encode(original))
        client, uploads = self._archive_with_capture(recording)
        key = recording.s3_key
        self.assertEqual(uploads, [(key, original)])
        redacted = silence_wav_spans(original, [(0, 500)])
        self.assertNotEqual(redacted, original)
        with patch.object(type(self.settings), 'get_s3_client', return_value=client), \
                self._spans():
            recording.write({'duration': 1})
            self.assertEqual(recording.redaction_state, 'pending')
            self.assertEqual(len(uploads), 1)
            self.env['connect.recording']._cron_redact_recordings()
        self.assertEqual(recording.redaction_state, 'silenced')
        self.assertEqual(base64.b64decode(recording.recording_attachment), redacted)
        self.assertEqual(uploads[-1], (key, redacted))
        self.assertEqual(recording.s3_key, key)
        self.assertEqual(recording.s3_checksum, hashlib.sha1(redacted).hexdigest())
        self.assertEqual(len(uploads), 2)

    def test_object_type_follows_the_audio_bytes_then_the_key(self):
        samples = (
            (b'RIFFxxxxWAVE', 'a.mp3', 'audio/wav'),
            (b'ID3' + bytes(9), 'a.wav', 'audio/mpeg'),
            (b'\xff\xfb\x90\x00' + bytes(8), 'a.wav', 'audio/mpeg'),
            (b'\xff\xf1\x50\x80' + bytes(8), 'a.mp3', 'audio/mpeg'),
            (b'unrecognised', 'a.mp3', 'audio/mpeg'),
            (b'unrecognised', 'a', 'audio/wav'),
        )
        for data, key, expected in samples:
            client = MagicMock()
            client.head_object.return_value = {'ContentLength': len(data)}
            _put_object(client, 'test-recordings', key, BytesIO(data), len(data))
            self.assertEqual(client.upload_fileobj.call_args.kwargs['ExtraArgs'],
                             {'ContentType': expected}, (data, key))

    def test_a_batch_refresh_builds_one_s3_client(self):
        recordings = self._recording(s3_key='first.wav') | self._recording(s3_key='second.wav')
        client = MagicMock()
        client.head_object.return_value = {'ContentLength': len(b'RIFFrewritten')}
        with patch.object(type(self.settings), 'get_s3_client',
                          return_value=client) as factory:
            recordings.write({'recording_attachment': base64.b64encode(b'RIFFrewritten')})
        factory.assert_called_once_with()
        self.assertEqual(client.upload_fileobj.call_count, 2)

    def test_unsilenced_rewrite_is_uploaded_and_silencing_overwrites_it(self):
        recording = self._recording(recording_attachment=base64.b64encode(_wav()))
        client, uploads = self._archive_with_capture(recording)
        key = recording.s3_key
        rewritten = _wav(b'\x30\x40')
        redacted = silence_wav_spans(rewritten, [(0, 500)])
        with patch.object(type(self.settings), 'get_s3_client', return_value=client), \
                self._spans():
            recording.write({'recording_attachment': base64.b64encode(rewritten)})
            self.assertEqual(uploads[-1], (key, rewritten))
            self.assertEqual(recording.redaction_state, 'pending')
            self.env['connect.recording']._cron_redact_recordings()
        self.assertEqual(base64.b64decode(recording.recording_attachment), redacted)
        self.assertEqual(len(uploads), 3)
        self.assertEqual(uploads[-1], (key, redacted))
        self.assertEqual(recording.s3_checksum, hashlib.sha1(redacted).hexdigest())
        self.assertEqual(recording.redaction_state, 'silenced')

    def test_failed_refresh_keeps_the_key_and_a_later_archive_run_refreshes_it(self):
        recording = self._recording()
        client, uploads = self._archive_with_capture(recording)
        key = recording.s3_key
        old_checksum = recording.s3_checksum
        upload = client.upload_fileobj.side_effect
        client.upload_fileobj.side_effect = ClientError(
            {'Error': {'Code': '503', 'Message': 'unavailable'}}, 'PutObject')
        with patch.object(type(self.settings), 'get_s3_client', return_value=client), \
                self.assertLogs('odoo.addons.connect_s3', 'WARNING'):
            recording.write({'recording_attachment': base64.b64encode(b'RIFFredacted')})
            self.env.cr.postcommit.run()
        client.delete_object.assert_not_called()
        self.assertEqual(recording.s3_key, key)
        self.assertEqual(recording.s3_checksum, old_checksum)
        self.assertTrue(recording.storage_pending)
        self.assertEqual(recording.storage_error, 'ClientError')
        client.upload_fileobj.side_effect = upload
        client.head_object.side_effect = lambda **_: {'ContentLength': len(b'RIFFredacted')}
        with patch.object(type(self.settings), 'get_s3_client', return_value=client):
            recording._migrate_to_s3(self.settings)
        self.assertEqual(uploads[-1], (key, b'RIFFredacted'))
        self.assertEqual(recording.s3_checksum, hashlib.sha1(b'RIFFredacted').hexdigest())
        self.assertFalse(recording.storage_error)

    def test_an_archive_still_behind_its_attachment_is_a_storage_failure(self):
        recording = self._recording(s3_key='copied.wav', s3_checksum='old')
        client = MagicMock()
        client.upload_fileobj.side_effect = ClientError(
            {'Error': {'Code': '503', 'Message': 'unavailable'}}, 'PutObject')
        with patch.object(type(self.settings), 'get_s3_client', return_value=client), \
                self.assertLogs('odoo.addons.connect_s3', 'WARNING'):
            with self.assertRaisesRegex(ValueError, 'behind the kept copy'):
                recording._migrate_to_s3(self.settings)

    def test_unsilenced_rewrite_keeps_the_s3_key_and_deletes_nothing(self):
        original = _wav()
        recording = self._recording(recording_attachment=base64.b64encode(original))
        client, uploads = self._archive_with_capture(recording)
        key = recording.s3_key
        unsilenced = b'ID3' + bytes(9)
        with patch.object(type(self.settings), 'get_s3_client', return_value=client), \
                self._spans():
            recording.write({'recording_attachment': base64.b64encode(unsilenced)})
            self.env.cr.postcommit.run()
        self.assertEqual(uploads, [(key, original), (key, unsilenced)])
        client.delete_object.assert_not_called()
        self.assertEqual(recording.s3_key, key)
        self.assertEqual(recording.redaction_state, 'pending')

    def test_rewrite_without_a_bucket_keeps_the_key_and_builds_no_client(self):
        recording = self._recording(s3_key='copied.wav', s3_checksum='old')
        self.settings.write({'s3_bucket': False})
        with patch.object(type(self.settings), 'get_s3_client') as client:
            recording.write({'recording_attachment': base64.b64encode(b'RIFFrewritten')})
            self.env.cr.postcommit.run()
        client.assert_not_called()
        self.assertEqual(recording.s3_key, 'copied.wav')
        self.assertFalse(recording.storage_error)

    def _media_url_recording(self):
        return self._recording(recording_attachment=False,
                               media_url='https://api.twilio.com/recording.wav')

    def test_audio_with_unsilenced_marks_is_archived_as_is(self):
        original = _wav()
        with self._spans():
            recording = self._media_url_recording()
        self.assertEqual(recording.redaction_state, 'pending')
        with self._spans(), \
                patch('odoo.addons.connect.models.recording.fetch_trusted_media',
                      return_value=(original, 'audio/wav')):
            client, uploads = self._archive_with_capture(recording)
        self.assertEqual(uploads, [(recording.s3_key, original)])
        self.assertTrue(recording.s3_key)
        self.assertEqual(recording.storage_attempts, 0)
        self.assertFalse(recording.storage_pending)
        self.assertEqual(recording.redaction_state, 'pending')

    def test_archive_uploads_the_original_and_silencing_overwrites_the_same_key(self):
        original = _wav()
        uploads = []
        client = self._s3_client(uploads)
        with self._spans():
            recording = self._media_url_recording()
        with patch.object(type(self.settings), 'get_s3_client', return_value=client), \
                self._spans(), \
                patch('odoo.addons.connect.models.recording.fetch_trusted_media',
                      return_value=(original, 'audio/wav')):
            recording._migrate_to_s3(self.settings)
            key = recording.s3_key
            self.assertEqual(uploads, [(key, original)])
            self.env['connect.recording']._cron_redact_recordings()
        redacted = silence_wav_spans(original, [(0, 500)])
        self.assertEqual(uploads, [(key, original), (key, redacted)])
        self.assertEqual(recording.s3_checksum, hashlib.sha1(redacted).hexdigest())
        self.assertEqual(recording.redaction_state, 'silenced')

    def test_a_refresh_that_fails_never_claims_silenced(self):
        original = _wav()
        recording = self._recording(recording_attachment=base64.b64encode(original))
        client, uploads = self._archive_with_capture(recording)
        key = recording.s3_key
        client.upload_fileobj.side_effect = ClientError(
            {'Error': {'Code': '503', 'Message': 'unavailable'}}, 'PutObject')
        with patch.object(type(self.settings), 'get_s3_client', return_value=client), \
                self._spans(), self.assertLogs('odoo.addons.connect_s3', 'WARNING'):
            recording.write({'duration': 1})
            self.env['connect.recording']._cron_redact_recordings()
        self.assertEqual(recording.redaction_state, 'failed')
        self.assertEqual(recording.redaction_note, 'A kept copy was not overwritten yet')
        self.assertEqual(recording.redaction_attempts, 1)
        self.assertEqual(recording.s3_key, key)
        self.assertFalse(recording.provider_delete_pending)
        client.delete_object.assert_not_called()

    def test_failed_archives_stay_queued_until_the_attempts_run_out(self):
        recording = self._recording()
        client = MagicMock()
        client.upload_fileobj.side_effect = ClientError(
            {'Error': {'Code': '503', 'Message': 'unavailable'}}, 'PutObject')
        with patch.object(type(self.settings), 'get_s3_client', return_value=client), \
                self.assertLogs('odoo.addons.connect_s3', 'ERROR'):
            for attempt in range(1, STORAGE_ATTEMPTS):
                self.env['connect.recording']._cron_store_recordings()
                self.assertTrue(recording.storage_pending)
                self.assertEqual(recording.storage_attempts, attempt)
            self.env['connect.recording']._cron_store_recordings()
            self.assertFalse(recording.storage_pending)
            self.assertEqual(recording.storage_attempts, STORAGE_ATTEMPTS)
            self.assertIn('unavailable', recording.storage_error)
            self.env['connect.recording']._cron_store_recordings()
        self.assertEqual(client.upload_fileobj.call_count, STORAGE_ATTEMPTS)
        admin = self.env['res.users'].create({
            'name': 'Admin', 'login': 'admin.s3.attempts',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id,
                                  self.env.ref('connect.group_admin').id])]})
        recording.with_user(admin).action_retry_storage()
        self.assertTrue(recording.storage_pending)
        self.assertEqual(recording.storage_attempts, 0)
        self.assertFalse(recording.storage_error)

    def test_playback_retains_provider_fallback_until_archived(self):
        recording = self._recording(recording_attachment=False,
                                    media_url='https://api.twilio.com/recording.wav')
        self.assertEqual(recording._get_media_src(True), '/connect/recording/%s' % recording.id)

    def test_failed_presign_retains_provider_playback(self):
        recording = self._recording(recording_attachment=False, s3_key='existing.wav',
                                    media_url='https://api.twilio.com/recording.wav')
        client = MagicMock()
        client.generate_presigned_url.side_effect = ValueError('invalid endpoint')
        with patch.object(type(self.settings), 'get_s3_client', return_value=client):
            self.assertEqual(recording._get_media_src(True), '/connect/recording/%s' % recording.id)

    def test_neutralized_settings_skip_s3_playback(self):
        recording = self._recording(s3_key='copied.wav')
        self.settings.write({'recording_storage': 'twilio', 's3_bucket': False})
        with patch.object(type(self.settings), 'get_s3_client') as client:
            self.assertTrue(recording._get_media_src(True))
        client.assert_not_called()

    def test_missing_bucket_skips_s3_playback(self):
        recording = self._recording(s3_key='copied.wav', recording_attachment=False,
                                    media_url=False)
        self.settings.write({'s3_bucket': False})
        with patch.object(type(self.settings), 'get_s3_client') as client:
            self.assertFalse(recording._get_media_src(True))
        client.assert_not_called()

    def test_inactive_backend_skips_s3_with_retained_bucket(self):
        recording = self._recording(s3_key='copied.wav', recording_attachment=False,
                                    media_url='https://api.twilio.com/recording.wav')
        self.settings.write({'recording_storage': 'twilio'})
        with patch.object(type(self.settings), 'get_s3_client') as client:
            self.assertEqual(recording._get_media_src(True), '/connect/recording/%s' % recording.id)
        client.assert_not_called()

    def test_cleanup_attempts_each_deleted_recording(self):
        recordings = self._recording(s3_key='first.wav') | self._recording(s3_key='second.wav')
        client = MagicMock()
        client.delete_object.side_effect = [ValueError('first deletion failed'), None]
        with patch.object(type(self.settings), 'get_s3_client', return_value=client), \
                self.assertLogs('odoo.addons.connect_s3.models.recording', level='ERROR'):
            recordings.unlink()
            client.delete_object.assert_not_called()
            self.env.cr.postcommit.run()
        self.assertEqual(client.delete_object.call_count, 2)
        self.assertFalse(recordings.exists())

    def test_rolled_back_unlink_keeps_the_s3_objects(self):
        recording = self._recording(s3_key='kept.wav')
        client = MagicMock()
        with patch.object(type(self.settings), 'get_s3_client', return_value=client):
            recording.unlink()
            client.delete_object.assert_not_called()
            # A rollback clears the post-commit hooks; a test cannot roll back
            # its own cursor, so it clears them the way the cursor does.
            self.env.cr.postcommit.clear()
            self.env.cr.postcommit.run()
        client.delete_object.assert_not_called()

    def test_retry_storage_requires_connect_admin(self):
        """The retry action checks the group the button is shown to."""
        from odoo.exceptions import AccessError
        recording = self._recording()
        user = self.env['res.users'].create({
            'name': 'Plain', 'login': 'plain.s3.retry',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id])]})
        with self.assertRaises(AccessError):
            recording.with_user(user).action_retry_storage()
        admin = self.env['res.users'].create({
            'name': 'Admin', 'login': 'admin.s3.retry',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id,
                                  self.env.ref('connect.group_admin').id])]})
        recording.with_user(admin).action_retry_storage()


WAV_HEADER = b'RIFF....WAVEfmt '


@tagged('post_install', '-at_install')
class TestS3Playback(HttpCase):
    """A FreeSWITCH recording reaches the browser from S3 with no local copy."""

    def setUp(self):
        super().setUp()
        self.payload = WAV_HEADER + b'0123456789abcdef'
        self.settings = self.env['connect.settings'].search([], limit=1)
        if not self.settings:
            self.settings = self.env['connect.settings'].create({})
        self.settings.write({'recording_storage': 's3', 's3_bucket': 'test-recordings'})
        self.client = MagicMock()
        self.client.download_fileobj.side_effect = (
            lambda bucket, key, output: output.write(self.payload))
        patcher = patch.object(type(self.settings), 'get_s3_client', return_value=self.client)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.key = 'connect/recordings/%s/fs-uuid.wav' % self.env.cr.dbname
        self.owner = self.env['res.users'].create({
            'name': 'Owner', 'login': 's3_owner', 'password': 's3_owner',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id,
                                  self.env.ref('connect.group_user').id])]})
        self.recording = self.env['connect.recording'].with_context(
            skip_transcription=True).create({
                'sid': 'fs-uuid',
                'source': 'freeswitch_voicemail',
                'status': 'completed',
                'caller_user': self.owner.id,
                'recording_filename': 'fs-uuid.wav',
                'recording_attachment': False,
                'media_url': False,
                's3_key': self.key,
            })

    def test_route_serves_s3_copy_without_local_attachment(self):
        self.authenticate('s3_owner', 's3_owner')
        response = self.url_open('/connect/recording/%d' % self.recording.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.payload)
        self.assertTrue(response.headers['Content-Type'].startswith('audio/'))
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertEqual(self.client.download_fileobj.call_args.args[:2],
                         ('test-recordings', self.key))

    def test_route_serves_s3_range(self):
        self.authenticate('s3_owner', 's3_owner')
        response = self.url_open('/connect/recording/%d' % self.recording.id,
                                 headers={'Range': 'bytes=0-3'})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b'RIFF')

    def test_route_hides_s3_copy_from_unauthorised_user(self):
        self.env['res.users'].create({
            'name': 'Outsider', 'login': 's3_outsider', 'password': 's3_outsider',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id])]})
        self.authenticate('s3_outsider', 's3_outsider')
        response = self.url_open('/connect/recording/%d' % self.recording.id)
        self.assertEqual(response.status_code, 404)
        self.client.download_fileobj.assert_not_called()

    def test_unreadable_s3_copy_is_a_404_not_a_500(self):
        self.client.download_fileobj.side_effect = ClientError(
            {'Error': {'Code': '503', 'Message': 'unavailable'}}, 'GetObject')
        self.authenticate('s3_owner', 's3_owner')
        with self.assertLogs('odoo.addons.connect.controllers.main', 'ERROR'):
            response = self.url_open('/connect/recording/%d' % self.recording.id)
        self.assertEqual(response.status_code, 404)

    def _recording_with_both_copies(self, **values):
        values.setdefault('recording_attachment', base64.b64encode(b'RIFFattachment-copy'))
        return self.env['connect.recording'].with_context(skip_transcription=True).create({
            'sid': 'both-copies', 'source': 'freeswitch_voicemail', 'status': 'completed',
            'caller_user': self.owner.id, 'recording_filename': 'both-copies.wav',
            's3_key': 'connect/recordings/%s/both-copies.wav' % self.env.cr.dbname, **values})

    def test_route_prefers_the_s3_copy_when_an_attachment_exists(self):
        recording = self._recording_with_both_copies()
        self.authenticate('s3_owner', 's3_owner')
        response = self.url_open('/connect/recording/%d' % recording.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.payload)

    def test_route_falls_back_to_the_attachment_when_s3_fails(self):
        recording = self._recording_with_both_copies()
        self.client.download_fileobj.side_effect = ClientError(
            {'Error': {'Code': '503', 'Message': 'unavailable'}}, 'GetObject')
        self.authenticate('s3_owner', 's3_owner')
        with self.assertLogs('odoo.addons.connect_s3', 'WARNING'):
            response = self.url_open('/connect/recording/%d' % recording.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'RIFFattachment-copy')

    def test_route_names_mp3_bytes_under_a_wav_key_as_mpeg(self):
        self.payload = b'ID3' + bytes(range(32))
        self.recording.write({'recording_filename': False})
        self.authenticate('s3_owner', 's3_owner')
        response = self.url_open('/connect/recording/%d' % self.recording.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Content-Type'], 'audio/mpeg')

    def test_freeswitch_voicemail_widget_in_s3_mode(self):
        path = '/connect/recording/%d' % self.recording.id
        call = self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'completed',
            'caller': '+15551234567', 'called': '+15559876543',
            'voicemail_url': path,
        })
        self.assertFalse(call.voicemail_s3_key)
        self.assertIn(path, call.voicemail_widget)
