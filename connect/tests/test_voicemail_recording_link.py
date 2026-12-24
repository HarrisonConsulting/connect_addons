# -*- coding: utf-8 -*-
"""A voicemail that plays one of our recordings is linked to it."""
import base64

from odoo.exceptions import ValidationError
from odoo.modules.module import load_script
from odoo.tests import TransactionCase, tagged
from odoo.tools.misc import file_path


@tagged('post_install', '-at_install')
class TestVoicemailRecordingBackfill(TransactionCase):

    def _call(self, url):
        return self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'no-answer', 'voicemail_url': url})

    def test_the_migration_links_both_own_addresses_once(self):
        recording = self.env['connect.recording'].with_context(skip_transcription=True).create(
            {'recording_attachment': base64.b64encode(b'RIFFaudio')})
        current = self._call('/connect/recording/%d' % recording.id)
        older = self._call(
            '/web/content?model=connect.recording&id=%d&field=recording_attachment' % recording.id)
        carrier = self._call('https://carrier.test/connect/recording/%d' % recording.id)
        gone = self._call('/connect/recording/999999999')
        self.env.flush_all()
        migration = load_script(
            file_path('connect/migrations/19.0.4.13.0/post-migrate.py'), 'connect_voicemail_link')
        migration.migrate(self.env.cr, '19.0.4.12.0')
        migration.migrate(self.env.cr, '19.0.4.12.0')
        self.env.invalidate_all()
        self.assertEqual(current.voicemail_recording_id, recording)
        self.assertEqual(older.voicemail_recording_id, recording)
        self.assertFalse(carrier.voicemail_recording_id)
        self.assertFalse(gone.voicemail_recording_id)

    def test_a_voicemail_cannot_play_another_calls_recording(self):
        other = self._call(False)
        recording = self.env['connect.recording'].with_context(skip_transcription=True).create(
            {'recording_attachment': base64.b64encode(b'RIFFaudio'), 'call': other.id})
        mine = self._call('/connect/recording/%d' % recording.id)
        with self.assertRaises(ValidationError):
            mine.write({'voicemail_recording_id': recording.id})
        other.write({'voicemail_url': '/connect/recording/%d' % recording.id,
                     'voicemail_recording_id': recording.id})
        self.assertEqual(other.voicemail_recording_id, recording)

    def test_the_migration_unlinks_another_calls_recording(self):
        owner = self._call(False)
        recording = self.env['connect.recording'].with_context(skip_transcription=True).create(
            {'recording_attachment': base64.b64encode(b'RIFFaudio'), 'call': owner.id})
        owner.write({'voicemail_url': '/connect/recording/%d' % recording.id,
                     'voicemail_recording_id': recording.id})
        stranger = self._call('/connect/recording/%d' % recording.id)
        self.env.flush_all()
        self.env.cr.execute('UPDATE connect_call SET voicemail_recording_id = %s WHERE id = %s',
                            (recording.id, stranger.id))
        migration = load_script(
            file_path('connect/migrations/19.0.4.13.2/post-migrate.py'), 'connect_voicemail_unlink')
        migration.migrate(self.env.cr, '19.0.4.13.1')
        self.env.invalidate_all()
        self.assertEqual(owner.voicemail_recording_id, recording)
        self.assertFalse(stranger.voicemail_recording_id)
