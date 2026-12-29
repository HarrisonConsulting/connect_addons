import os
from unittest.mock import MagicMock, patch

from odoo.tests import TransactionCase, tagged

from odoo.addons.connect.tools.job import job_transaction


@tagged('post_install', '-at_install')
class TestVoicemailMediaHost(TransactionCase):
    def test_untrusted_host_is_never_fetched(self):
        settings = self.env['connect.settings'].search([], limit=1)
        if not settings:
            settings = self.env['connect.settings'].create({})
        settings.write({'recording_storage': 's3', 's3_bucket': 'test-recordings'})
        call = self.env['connect.call'].create({
            'voicemail_url': 'https://evil.example.invalid/vm.mp3',
            'voicemail_sid': 'RE_untrusted',
        })
        s3 = MagicMock()
        with patch.object(type(settings), 'get_s3_client', return_value=s3), \
                patch.object(type(settings), '_s3_object_verified', return_value=False), \
                patch.object(type(settings), '_is_trusted_media_url', return_value=False), \
                patch('odoo.addons.connect_pbx.models.call.fetch_trusted_media') as get:
            call._store_voicemail_as_attachment()
            call._migrate_voicemail_to_s3(settings)
        get.assert_not_called()
        s3.upload_fileobj.assert_not_called()

    def test_the_copy_of_an_earlier_voicemail_is_forgotten_until_the_new_one_is_stored(self):
        settings = self.env['connect.settings'].search([], limit=1) or self.env['connect.settings'].create({})
        settings.write({'recording_storage': 's3', 's3_bucket': 'test-recordings'})
        call = self.env['connect.call'].create({
            'voicemail_url': 'https://media.example.invalid/vm.mp3', 'voicemail_sid': 'RE_second',
            'voicemail_s3_key': 'connect/voicemails/db/RE_first.mp3'})
        call._on_voicemail_arrival('RE_second')
        self.assertFalse(call.voicemail_s3_key)
        s3 = MagicMock()
        with patch.object(type(settings), 'get_s3_client', return_value=s3), \
                patch.object(type(settings), '_s3_object_verified',
                             side_effect=lambda *_args: s3.upload_fileobj.called), \
                patch.object(type(settings), '_is_trusted_media_url', return_value=True), \
                patch('odoo.addons.connect_pbx.models.call.fetch_trusted_media', return_value=(b'ID3', 'audio/mpeg')):
            call._store_queued_voicemail()
        s3.upload_fileobj.assert_called_once()
        self.assertEqual(call.voicemail_s3_key, call._voicemail_s3_object_key())
        self.assertFalse(call.voicemail_store_pending)

    def test_the_key_of_an_object_that_was_found_is_saved_before_its_audio_is_read(self):
        settings = self.env['connect.settings'].search([], limit=1) or self.env['connect.settings'].create({})
        settings.write({'recording_storage': 's3', 's3_bucket': 'test-recordings'})
        call = self.env['connect.call'].create({
            'voicemail_url': 'https://media.example.invalid/vm.mp3', 'voicemail_sid': 'RE_found'})
        s3 = MagicMock()
        with patch.object(type(settings), 'get_s3_client', return_value=s3), \
                patch.object(type(settings), '_s3_object_verified', return_value=True), \
                patch.object(type(self.env['ir.cron']), '_commit_progress', return_value=60.0) as commit, \
                job_transaction(self.env):
            s3.download_fileobj.side_effect = lambda *_args: self.assertTrue(commit.called)
            os.unlink(call._download_voicemail_audio())
        s3.download_fileobj.assert_called_once()
        self.assertEqual(call.voicemail_s3_key, call._voicemail_s3_object_key())
