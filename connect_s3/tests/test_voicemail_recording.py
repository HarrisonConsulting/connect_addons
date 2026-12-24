"""A voicemail whose recording is held only in S3 is read and played from S3."""
import base64
import os
from unittest.mock import MagicMock, patch

from odoo import Command
from odoo.tests import HttpCase, tagged

AUDIO = b'ID3s3-only-audio'


@tagged('post_install', '-at_install')
class TestS3Voicemail(HttpCase):

    def setUp(self):
        super().setUp()
        settings = self.env['connect.settings'].search([], limit=1) \
            or self.env['connect.settings'].create({})
        settings.write({'recording_storage': 's3', 's3_bucket': 'test-recordings'})
        self.s3 = MagicMock()
        self.s3.download_fileobj.side_effect = lambda bucket, key, media: media.write(AUDIO)
        self.startPatcher(patch.object(
            type(settings), 'get_s3_client', autospec=True, return_value=self.s3))
        owner = self.env['res.users'].create({
            'name': 'vm_owner', 'login': 'vm_owner', 'password': 'vm_owner',
            'group_ids': [Command.set([
                self.env.ref('base.group_user').id, self.env.ref('connect.group_user').id])],
        })
        self.call = self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'no-answer', 'caller_user': owner.id})
        recording = self.env['connect.recording'].with_context(skip_transcription=True).create(
            {'status': 'completed', 'recording_filename': 'vm.wav', 'call': self.call.id})
        recording.write({'s3_key': 'connect/recordings/test/vm.wav'})
        self.assertFalse(recording.recording_attachment or recording.media_url)
        self.call.write({
            'voicemail_url': '/connect/recording/%d' % recording.id,
            'voicemail_recording_id': recording.id})

    def test_the_voicemail_audio_is_read_from_the_recording(self):
        path = self.call._download_voicemail_audio()
        self.addCleanup(os.unlink, path)
        with open(path, 'rb') as media:
            self.assertEqual(media.read(), AUDIO)
        self.assertEqual(self.s3.download_fileobj.call_args.args[1], 'connect/recordings/test/vm.wav')

    def test_the_voicemail_route_serves_the_s3_copy(self):
        self.authenticate('vm_owner', 'vm_owner')
        response = self.url_open('/connect/voicemail/%d' % self.call.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, AUDIO)
        self.assertEqual(response.headers['Content-Type'], 'audio/mpeg')

    def test_a_server_error_from_s3_is_transient(self):
        from botocore.exceptions import ClientError
        Recording = self.env['connect.recording']
        for status, expected in ((503, True), (403, False)):
            error = ClientError({'ResponseMetadata': {'HTTPStatusCode': status}}, 'GetObject')
            self.assertEqual(Recording._is_transient_error(error), expected)
