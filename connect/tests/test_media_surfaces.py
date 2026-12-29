# -*- coding: utf-8 -*-
"""Players, empty states and message previews render from one helper."""

from odoo import Command
from odoo.tests import TransactionCase, tagged

from odoo.addons.connect.models.media_html import (
    audio_player, image_link, placeholder, video_player)


@tagged('post_install', '-at_install')
class TestMediaHtml(TransactionCase):

    def test_audio_player_loads_metadata_only(self):
        html = str(audio_player('/connect/recording/1'))
        self.assertIn('preload="metadata"', html)
        self.assertIn('controls', html)
        self.assertNotIn('id="sound_file"', html)

    def test_source_is_escaped(self):
        html = str(audio_player('x"><script>alert(1)</script>'))
        self.assertNotIn('<script>', html)

    def test_image_and_video_open_in_a_new_tab(self):
        for html in (str(image_link('/m/1')), str(video_player('/m/1', 'video/mp4'))):
            self.assertIn('href="/m/1"', html)
            self.assertIn('target="_blank"', html)
            self.assertIn('rel="noopener"', html)
            self.assertNotIn('style=', html)

    def test_placeholder_tones(self):
        self.assertIn('text-muted', str(placeholder('Gone')))
        self.assertIn('text-danger', str(placeholder('Gone', 'danger')))
        self.assertNotIn('<i>', str(placeholder('Gone')))
        self.assertIn('&lt;b&gt;', str(placeholder('<b>')))


@tagged('post_install', '-at_install')
class TestRecordingSurfaces(TransactionCase):

    def test_stored_recording_plays_from_the_recording_route(self):
        rec = self.env['connect.recording'].create({'recording_attachment': 'UklGRg=='})
        self.assertEqual(rec.get_attachment_media_url(), '/connect/recording/%s' % rec.id)
        self.assertIn('/connect/recording/%s' % rec.id, rec.recording_widget)

    def test_recording_without_audio_says_why(self):
        rec = self.env['connect.recording'].create({})
        self.assertFalse(rec.recording_widget)
        rec.write({'provider_delete_pending': True})
        rec.invalidate_recordset(['recording_widget'])
        self.assertIn('Recording is being archived', rec.recording_widget)
        rec.write({'provider_delete_pending': False, 'provider_delete_error': 'locked'})
        rec.invalidate_recordset(['recording_widget'])
        self.assertIn('Recording unavailable: locked', rec.recording_widget)

    def test_call_shows_the_recording_transcript_failure(self):
        call = self.env['connect.call'].create({})
        self.env['connect.recording'].create({
            'call': call.id, 'transcription_error': 'quota exceeded'})
        self.assertEqual(call.recording_transcription_error, 'quota exceeded')
        self.assertTrue(self.env['connect.call'].search_count([
            ('id', '=', call.id), ('recording_ids', '!=', False)]))


@tagged('post_install', '-at_install')
class TestMessagePreview(TransactionCase):

    def _message(self, body, content_type=None):
        vals = {'from_number': '+15551230001', 'to_number': '+15551230002', 'body': body}
        if content_type:
            vals['media_ids'] = [Command.create({'content_type': content_type, 'media_url': 'x'})]
        return self.env['connect.message'].create(vals)

    def test_text_wins(self):
        self.assertEqual(self._message('hello', 'image/png').preview, 'hello')

    def test_media_only_messages_are_named(self):
        self.assertEqual(self._message('', 'image/jpeg').preview, 'Photo')
        self.assertEqual(self._message('', 'audio/ogg').preview, 'Voice message')
        self.assertEqual(self._message('', 'video/mp4').preview, 'Video')
        self.assertEqual(self._message('', 'application/pdf').preview, 'Attachment')
        self.assertEqual(self._message('').preview, '')
