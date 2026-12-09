import base64
import importlib.util
import os
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestNgRecordingMedia(TransactionCase):
    def _recording(self, **values):
        return self.env['connect.recording'].with_context(skip_transcription=True).create(values)

    def test_materialized_attachment_reaches_file_consumers(self):
        recording = self._recording(recording_attachment=base64.b64encode(b'RIFFaudio'))
        path = recording._download_recording_audio()
        try:
            with open(path, 'rb') as audio:
                self.assertEqual(audio.read(), b'RIFFaudio')
        finally:
            os.unlink(path)

    def test_provider_media_uses_provider_auth_and_closes_response(self):
        recording = self._recording(media_url='https://api.twilio.com/recording.wav')
        response = MagicMock(status_code=200, headers={'Content-Length': '9'})
        response.__enter__.return_value = response
        response.iter_content.return_value = [b'RIFF', b'audio']
        with patch.object(type(self.env['connect.settings']), '_get_media_auth',
                          return_value=('account', 'secret')) as auth, \
                patch.object(type(self.env['connect.settings']), '_is_trusted_media_url',
                             return_value=True), \
                patch('odoo.addons.connect.models.media_fetch.requests.get', return_value=response) as get:
            data = BytesIO()
            recording._fetch_media_to(data)
        self.assertEqual(data.getvalue(), b'RIFFaudio')
        auth.assert_called_once_with(recording.media_url)
        self.assertEqual(get.call_args.kwargs['auth'], ('account', 'secret'))
        response.__exit__.assert_called_once()

    def test_untrusted_media_host_is_refused_before_download(self):
        recording = self._recording(media_url='https://evil.example.com/recording.wav')
        with patch('odoo.addons.connect.models.media_fetch.requests.get') as get:
            with self.assertRaisesRegex(UserError, 'not a trusted provider host'):
                recording._fetch_media_to(BytesIO())
        get.assert_not_called()

    def test_failed_materialization_removes_partial_file(self):
        recording = self._recording()
        paths = []

        def fail(_recording, media):
            paths.append(media.name)
            media.write(b'partial')
            raise ValueError('download failed')

        with patch.object(type(recording), '_fetch_media_to', fail):
            with self.assertRaisesRegex(ValueError, 'download failed'):
                recording._download_recording_audio()
        self.assertTrue(paths)
        self.assertFalse(os.path.exists(paths[0]))

    def test_upgrade_retires_only_the_removed_cron(self):
        cron = self.env.ref('connect.ir_cron_retry_stuck_finalizations', raise_if_not_found=False)
        if not cron:
            cron = self.env['ir.cron'].create({
                'name': 'Legacy call finalization',
                'model_id': self.env['ir.model']._get_id('connect.call'),
                'state': 'code', 'code': 'model._retry_stuck_finalizations()',
            })
            self.env['ir.model.data'].create({
                'module': 'connect', 'name': 'ir_cron_retry_stuck_finalizations',
                'model': 'ir.cron', 'res_id': cron.id, 'noupdate': True,
            })
        cron.write({'active': True, 'code': 'model._retry_stuck_finalizations()'})
        replacement = self.env.ref('connect.cron_reconcile_stale_calls')
        before = replacement.active
        path = Path(__file__).parents[1] / 'migrations/19.0.4.4.14/post-migration.py'
        spec = importlib.util.spec_from_file_location('retire_connect_cron', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        migration.migrate(self.env.cr, '19.0.4.4.13')
        migration.migrate(self.env.cr, '19.0.4.4.13')
        self.assertFalse(cron.active)
        self.assertEqual(replacement.active, before)
        cron.write({'active': True, 'code': 'model._cron_reconcile_stale_calls()'})
        migration.migrate(self.env.cr, '19.0.4.4.13')
        self.assertTrue(cron.active)
