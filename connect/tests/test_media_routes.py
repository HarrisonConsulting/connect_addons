# -*- coding: utf-8 -*-
"""Media routes answer HTTP Range, keep the stored type and check access; carrier copies stay safe."""

import base64
import io
from unittest.mock import MagicMock, patch

from odoo import Command
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, TransactionCase, tagged

from odoo.addons.connect.models.carrier_copy import redact_urls
from .test_message_media import CARRIER, PNG, MediaCase

AUDIO = b'ID3' + bytes(range(64))
FETCH = 'odoo.addons.connect.controllers.main.fetch_trusted_media'


@tagged('post_install', '-at_install')
class TestRedactUrls(TransactionCase):

    def test_userinfo_and_signature_are_dropped(self):
        text = 'bad https://user:pass@carrier.test/ME1?X-Amz-Signature=secret and http://a@b.test/p'
        self.assertEqual(redact_urls(text), 'bad carrier.test and b.test')

    def test_password_containing_a_slash_is_dropped(self):
        self.assertEqual(
            redact_urls('bad https://user:pa/ss@carrier.test/ME1?sig=secret'), 'bad carrier.test')

    def test_plain_host_is_kept(self):
        self.assertEqual(redact_urls('see https://carrier.test/x'), 'see carrier.test')


@tagged('post_install', '-at_install')
class TestCarrierCopyAdmin(MediaCase):

    def _user(self, login, *xmlids):
        return self.env['res.users'].create({
            'name': login, 'login': login,
            'group_ids': [Command.set([self.env.ref(x).id for x in xmlids])],
        })

    def test_connect_admin_without_system_rights_can_retry(self):
        admin = self._user('connect_only_admin', 'base.group_user', 'connect.group_admin')
        self.assertFalse(admin.has_group('base.group_system'))
        media = self._media()
        media.write({'provider_delete_attempts': 3, 'provider_delete_pending': False})
        media.with_user(admin).action_retry_provider_delete()
        self.assertEqual(media.provider_delete_attempts, 0)
        self.assertTrue(media.provider_delete_pending)

    def test_connect_user_cannot_retry(self):
        user = self._user('connect_plain_user', 'base.group_user', 'connect.group_user')
        with self.assertRaises(AccessError):
            self._media().with_user(user).action_retry_provider_delete()

    def test_settings_hide_delete_toggle_without_a_provider(self):
        settings = self.env['connect.settings'].sudo()
        type_ = type(settings)
        with patch.object(type_, '_provider_can_delete_media', return_value=False):
            self.assertFalse(settings.new({}).provider_can_delete_media)
        with patch.object(type_, '_provider_can_delete_media', return_value=True):
            self.assertTrue(settings.new({}).provider_can_delete_media)


@tagged('post_install', '-at_install')
class TestArchiveSeam(MediaCase):

    def test_widget_shows_unavailable_only_without_any_archived_copy(self):
        media = self._media()
        media.provider_delete_error = 'carrier kept'
        self.assertIn('Media unavailable', self.message.media_widget)
        with patch.object(type(media), '_archive_available', return_value=True):
            self.message.invalidate_recordset(['media_widget'])
            self.assertNotIn('Media unavailable', self.message.media_widget)
            self.assertIn('/connect/message/media/%d' % media.id, self.message.media_widget)

    def test_attachment_copy_counts_as_archived(self):
        media = self._media(provider_delete_error='carrier kept', content=base64.b64encode(PNG))
        self.assertTrue(media._archive_available())
        self.assertNotIn('Media unavailable', self.message.media_widget)

    def test_switch_to_carrier_kept_serves_the_stored_copy(self):
        media = self._media(content=base64.b64encode(PNG))
        self.env['connect.settings'].sudo().set_param('recording_storage', 'twilio')
        self.assertEqual(media._media_bytes(), (PNG, 'image/png'))
        self.assertEqual(self.events, [])

    def test_switch_from_other_storage_serves_the_retained_copy_without_the_carrier(self):
        media = self._media()
        self.assertFalse(media.content)
        with patch.object(type(media), '_archive_available', return_value=True), \
                patch.object(type(media), '_read_archive_copy',
                             return_value=(PNG, 'image/png')):
            self.assertFalse(media._ingest_archive_copy())
            self.assertEqual(media._media_bytes(), (PNG, 'image/png'))
        self.assertEqual(self.events, [])
        self.assertFalse(media.content)

    def test_nothing_retained_and_carrier_gone_is_an_error_not_a_stale_copy(self):
        self.download = ValueError('carrier deleted it')
        with self.assertRaises(ValueError):
            self._media()._media_bytes()


@tagged('post_install', '-at_install')
class TestMediaRoutes(MediaCase, HttpCase):

    def _login_user(self, login, *xmlids):
        return self.env['res.users'].create({
            'name': login, 'login': login, 'password': login,
            'group_ids': [Command.set([self.env.ref(x).id for x in xmlids])],
        })

    def setUp(self):
        super().setUp()
        self.owner = self._login_user(
            'route_owner', 'base.group_user', 'connect.group_user')
        self.portal = self._login_user('route_portal', 'base.group_portal')
        self.message.sender_user = self.owner
        self.media = self._media(content=base64.b64encode(PNG))
        self.recording = self.env['connect.recording'].with_context(
            skip_transcription=True).create({
                'caller_user': self.owner.id,
                'recording_filename': 'r1.mp3',
                'recording_attachment': base64.b64encode(AUDIO),
            })
        self.call = self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'completed',
            'caller': '+15551234567', 'called': '+15559876543',
            'caller_user': self.owner.id,
            'voicemail_url': 'https://carrier.test/VM1',
        })

    def _assert_range(self, url):
        response = self.url_open(url, headers={'Range': 'bytes=2-5'})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.headers['Accept-Ranges'], 'bytes')
        self.assertTrue(response.headers['Content-Range'].startswith('bytes 2-5/'))
        self.assertEqual(len(response.content), 4)
        return response

    def test_message_media_answers_a_range(self):
        self.authenticate('route_owner', 'route_owner')
        response = self._assert_range('/connect/message/media/%d' % self.media.id)
        self.assertEqual(response.content, PNG[2:6])
        self.assertEqual(response.headers['Content-Type'], 'image/png')
        self.assertEqual(self.url_open('/connect/message/media/%d' % self.media.id).status_code, 200)

    def test_recording_route_uses_the_stored_type_and_answers_a_range(self):
        self.authenticate('route_owner', 'route_owner')
        url = '/connect/recording/%d' % self.recording.id
        response = self._assert_range(url)
        self.assertEqual(response.content, AUDIO[2:6])
        self.assertEqual(response.headers['Content-Type'], 'audio/mpeg')
        self.recording.write({
            'recording_filename': 'r1.wav', 'recording_attachment': base64.b64encode(b'RIFFxxxxWAVE')})
        self.assertIn('wav', self.url_open(url).headers['Content-Type'])

    def test_stored_type_follows_the_audio_bytes_when_the_name_does_not_decide(self):
        self.recording.write({'recording_filename': False})
        samples = {
            'audio/wav': b'RIFFxxxxWAVE',
            'audio/mpeg': b'ID3' + bytes(8),
        }
        for expected, data in samples.items():
            self.assertEqual(self.recording._stored_content_type(data), expected)
        self.assertEqual(self.recording._stored_content_type(b'\xff\xfb\x90\x00'), 'audio/mpeg')
        self.recording.write({'recording_filename': 'r1.mp3'})
        self.assertEqual(self.recording._stored_content_type(b'RIFFxxxxWAVE'), 'audio/wav')
        self.assertEqual(self.recording._stored_content_type(b'unrecognised'), 'audio/mpeg')

    def test_mpeg_sync_excludes_the_reserved_layer_and_version_and_adts_aac(self):
        from odoo.addons.connect.models.media_fetch import sniffed_audio_type
        self.assertEqual(sniffed_audio_type(b'\xff\xfb\x90\x00'), 'audio/mpeg')
        self.assertEqual(sniffed_audio_type(b'\xff\xf3\x90\x00'), 'audio/mpeg')
        for data in (b'\xff\xf1\x50\x80', b'\xff\xf9\x50\x80', b'\xff\xeb\x90\x00', b'\xff'):
            self.assertIsNone(sniffed_audio_type(data))

    def test_unreadable_archive_without_a_carrier_copy_is_a_404_that_logs_the_id_only(self):
        self.authenticate('route_owner', 'route_owner')
        error = ValueError('failed https://u:p@store.test/r1.mp3?X-Amz-Signature=secret')
        with patch.object(type(self.recording), '_download_recording_audio', side_effect=error), \
                self.assertLogs('odoo.addons.connect.controllers.main', 'ERROR') as logs:
            response = self.url_open('/connect/recording/%d' % self.recording.id)
        self.assertEqual(response.status_code, 404)
        self.assertIn(str(self.recording.id), logs.output[0])
        for secret in ('secret', 'u:p', 'store.test'):
            self.assertNotIn(secret, logs.output[0])

    def test_recording_route_hides_the_recording_from_a_portal_user(self):
        self.authenticate('route_portal', 'route_portal')
        self.assertEqual(self.url_open('/connect/recording/%d' % self.recording.id).status_code, 404)

    def test_recording_route_hides_a_recording_the_user_does_not_own(self):
        self._login_user('route_other_rec', 'base.group_user', 'connect.group_user')
        self.authenticate('route_other_rec', 'route_other_rec')
        self.assertEqual(self.url_open('/connect/recording/%d' % self.recording.id).status_code, 404)

    def test_voicemail_without_a_carrier_type_is_served_as_audio(self):
        self.authenticate('route_owner', 'route_owner')
        for announced in ('', 'binary/octet-stream', 'application/octet-stream'):
            with patch(FETCH, return_value=(AUDIO, announced)):
                response = self.url_open('/connect/voicemail/%d' % self.call.id)
            self.assertEqual(response.headers['Content-Type'], 'audio/wav', announced)
        with patch(FETCH, return_value=(AUDIO, 'audio/mpeg')):
            response = self.url_open('/connect/voicemail/%d' % self.call.id)
        self.assertEqual(response.headers['Content-Type'], 'audio/mpeg')

    def test_stored_recording_without_an_audio_type_is_served_as_audio(self):
        self.authenticate('route_owner', 'route_owner')
        self.recording.write({
            'recording_filename': 'r1.bin',
            'recording_attachment': base64.b64encode(b'unrecognised'),
        })
        self.assertEqual(
            self.url_open('/connect/recording/%d' % self.recording.id).headers['Content-Type'],
            'audio/wav')

    def test_voicemail_route_proxies_with_a_range_for_the_owner(self):
        self.authenticate('route_owner', 'route_owner')
        with patch(FETCH, return_value=(AUDIO, 'audio/mpeg')) as fetch:
            self._assert_range('/connect/voicemail/%d' % self.call.id)
        self.assertEqual(fetch.call_args.args[1], 'https://carrier.test/VM1')

    def test_voicemail_route_hides_the_call_from_a_portal_user(self):
        self.authenticate('route_portal', 'route_portal')
        with patch(FETCH, return_value=(AUDIO, 'audio/mpeg')) as fetch:
            self.assertEqual(self.url_open('/connect/voicemail/%d' % self.call.id).status_code, 404)
        fetch.assert_not_called()

    def test_voicemail_route_hides_a_call_the_user_does_not_own(self):
        self._login_user('route_other', 'base.group_user', 'connect.group_user')
        self.authenticate('route_other', 'route_other')
        with patch(FETCH, return_value=(AUDIO, 'audio/mpeg')) as fetch:
            self.assertEqual(self.url_open('/connect/voicemail/%d' % self.call.id).status_code, 404)
        fetch.assert_not_called()

    def test_proxy_failure_logs_the_host_only(self):
        self.authenticate('route_owner', 'route_owner')
        error = ValueError('failed https://u:p@carrier.test/VM1?X-Amz-Signature=secret')
        with patch(FETCH, side_effect=error), \
                self.assertLogs('odoo.addons.connect.controllers.main', 'ERROR') as logs:
            self.assertEqual(self.url_open('/connect/voicemail/%d' % self.call.id).status_code, 502)
        self.assertIn('carrier.test', logs.output[0])
        for secret in ('secret', 'u:p', '/VM1'):
            self.assertNotIn(secret, logs.output[0])


@tagged('post_install', '-at_install')
class TestRecordingFetchPath(MediaCase):

    def _recording(self, url):
        return self.env['connect.recording'].with_context(skip_transcription=True).create({
            'media_url': url})

    def test_recording_fetch_refuses_an_untrusted_host(self):
        with patch('odoo.addons.connect.models.media_fetch.requests.get') as get:
            with self.assertRaises(UserError):
                self._recording('https://evil.test/RE1')._fetch_media_to(io.BytesIO())
        get.assert_not_called()

    def test_recording_fetch_checks_every_redirect_hop(self):
        hop = MagicMock(status_code=302, headers={'Location': 'https://evil.test/x'})
        hop.__enter__.return_value = hop
        with patch('odoo.addons.connect.models.media_fetch.requests.get', return_value=hop) as get:
            with self.assertRaises(UserError):
                self._recording(CARRIER + 'RE2')._fetch_media_to(io.BytesIO())
        self.assertEqual(get.call_count, 1)
