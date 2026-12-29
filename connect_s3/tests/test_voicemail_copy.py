import os
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

from odoo.tests import HttpCase, tagged

from odoo.addons.connect_pbx.tests.common_voicemail_copy import AUDIO, SID, URL, VoicemailCopyMixin

BUCKET = 'https://bucket.test/'


@tagged('post_install', '-at_install')
class TestVoicemailCopyInS3(VoicemailCopyMixin, HttpCase):
    """Voicemails kept in the bucket."""

    STORAGE = 's3'

    def _configure(self):
        self.settings.write({'recording_storage': 's3', 's3_bucket': 'test-recordings'})
        self.objects = {}
        self.refused = False
        client = MagicMock()
        client.upload_fileobj.side_effect = self._upload
        client.download_fileobj.side_effect = self._download
        client.delete_object.side_effect = lambda Bucket, Key: self.objects.pop(Key, None)
        client.head_object.side_effect = lambda Bucket, Key: {'ContentLength': len(self.objects.get(Key, b''))}
        client.generate_presigned_url.side_effect = lambda _name, Params, ExpiresIn: BUCKET + Params['Key']
        self.startPatcher(patch.object(type(self.settings), 'get_s3_client', return_value=client))

    def _upload(self, media, _bucket, key, **_options):
        if self.refused is True or self.refused and key.startswith(self.refused):
            raise ClientError({'Error': {'Code': '503', 'Message': 'away'}}, 'PutObject')
        self.objects[key] = media.read()

    def _download(self, _bucket, key, media):
        if key not in self.objects:
            raise ClientError({'Error': {'Code': '404', 'Message': 'missing'}}, 'GetObject')
        media.write(self.objects[key])

    def _bucket(self, url):
        return self.objects.get(url.removeprefix(BUCKET))

    def _bucket_holds(self, audio):
        """Whether a voicemail object holds AUDIO. The archived recording has its own key."""
        return any(key.startswith('connect/voicemails/') and held == audio for key, held in self.objects.items())

    def _own_copy(self):
        return bool(self.call.voicemail_s3_key)

    def test_a_voicemail_kept_as_a_file_after_a_failed_upload_plays(self):
        self._report_recording()
        self.refused = True
        with self.assertLogs('odoo.addons.connect_s3.models.call', 'ERROR'):
            self._leave_voicemail()
        self.refused = False
        self.assertTrue(self.call.voicemail_attachment_id)
        self._run_jobs()
        self.assertFalse(self.carrier.audio, 'the carrier copy was deleted')
        self._assert_everywhere()

    def test_the_carrier_copy_goes_after_a_listener_finds_the_object(self):
        """The storage job uploaded the voicemail and ended before it saved the key."""
        recording = self._report_recording()
        self._leave_voicemail()
        self.env['connect.recording']._cron_store_recordings()
        self.call.write({'voicemail_s3_key': False, 'voicemail_store_pending': True})
        recording.provider_delete_pending = True
        self.env['connect.recording']._cron_delete_provider_recordings()
        self.assertFalse(recording.provider_delete_pending, 'the delete waits for storage')
        self.assertTrue(self.carrier.audio)
        os.unlink(self.call._download_voicemail_audio())
        self.assertTrue(self._own_copy())
        self._store_voicemails()
        self.assertFalse(self.call.voicemail_store_pending)
        self.assertTrue(recording.provider_delete_pending)
        self._run_jobs()
        self.assertFalse(self.carrier.audio, 'the carrier copy was deleted')
        self._assert_everywhere()

    def test_a_voicemail_not_yet_moved_to_the_bucket_plays(self):
        self.settings.sudo().set_param('recording_storage', 'twilio')
        recording = self._report_recording()
        self._leave_voicemail()
        self.assertFalse(self._own_copy())
        self.settings.sudo().set_param('recording_storage', 's3')
        recording._migrate_to_s3(self.settings)
        self.env['connect.recording']._cron_delete_provider_recordings()
        self.assertFalse(self.carrier.audio, 'the carrier copy was deleted')
        self.assertEqual(self.objects.get(self.call._voicemail_s3_object_key()), AUDIO)
        self._assert_everywhere()

    def test_moving_takes_the_silenced_audio_and_not_an_older_file(self):
        recording = self._deleted_long_ago()
        self._silence(recording)
        self.call.voicemail_attachment_id = self.env['ir.attachment'].create({
            'name': 'older', 'raw': AUDIO, 'res_model': 'connect.call', 'res_id': self.call.id})
        self.call._migrate_voicemail_to_s3(self.settings)
        self.assertEqual(self.objects[self.call.voicemail_s3_key], b'RIFF silenced')

    def _run_silencing(self, recording):
        recording.redaction_next_at = False
        Recording = type(recording)
        with patch.object(Recording, '_redaction_spans', return_value=[(0, 1)]), \
                patch.object(Recording, '_silenced_audio', return_value=(b'RIFF silenced', 'note')):
            Recording._cron_redact_recordings(self.env['connect.recording'])
        self.env.invalidate_all()

    def test_a_recording_is_not_silenced_until_the_voicemail_object_is(self):
        recording = self._report_recording()
        self._leave_voicemail()
        self._run_jobs()
        recording.redaction_state = 'pending'
        self.refused = 'connect/voicemails/'
        self._run_silencing(recording)
        self.assertEqual(recording.redaction_state, 'failed')
        self.assertTrue(self._bucket_holds(AUDIO), 'the voicemail object still has the card data')
        self.refused = False
        self._run_silencing(recording)
        self.assertEqual(recording.redaction_state, 'silenced')
        self.assertFalse(self._bucket_holds(AUDIO))
        self._assert_everywhere(b'RIFF silenced')

    def test_silencing_fails_while_the_bucket_cannot_be_reached(self):
        self._report_recording()
        self._leave_voicemail()
        self.settings.s3_bucket = False
        with self.assertRaises(ValueError):
            self.call._overwrite_voicemail_copy(b'RIFF silenced')

    def test_moving_a_voicemail_after_its_carrier_copy_went(self):
        self._deleted_long_ago()
        self.call._migrate_voicemail_to_s3(self.settings)
        self.assertTrue(self._own_copy())
        self._assert_everywhere()

    def test_an_object_that_is_gone_is_replaced_by_the_recording(self):
        self._report_recording()
        self._leave_voicemail()
        self._run_jobs()
        del self.objects[self.call.voicemail_s3_key]
        path = self.call._download_voicemail_audio()
        with open(path, 'rb') as media:
            self.assertEqual(media.read(), AUDIO)
        self.assertEqual(self.call.voicemail_url, URL)
        self.assertEqual(self.call.voicemail_sid, SID)
