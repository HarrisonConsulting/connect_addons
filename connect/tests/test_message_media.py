# -*- coding: utf-8 -*-
"""Message media is archived, verified, then deleted at the carrier, and served from our route."""

import base64
from itertools import groupby
from unittest.mock import patch

from odoo import Command
from odoo.tests import HttpCase, TransactionCase, tagged

PNG = b'\x89PNG\r\n\x1a\ncarrier-image'
CARRIER = 'https://carrier.test/'


class MediaCase(TransactionCase):

    def setUp(self):
        super().setUp()
        settings = self.env['connect.settings'].sudo()
        settings.set_param('recording_storage', 'odoo_filestore')
        settings.set_param('delete_provider_media', True)
        # A copy of a production database is neutralized, and then no copy is queued.
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', False)
        self.events = []
        self.deleted = []
        self.owned = True
        self.download = (PNG, 'image/png')
        self.startPatcher(patch.object(
            type(settings), '_is_trusted_media_url', autospec=True,
            side_effect=lambda rec, url: (url or '').startswith(CARRIER)))
        Media = type(self.env['connect.message.media'])
        self.startPatcher(patch.object(
            Media, '_provider_owns_copy', autospec=True,
            side_effect=lambda rec: self.owned))
        self.startPatcher(patch.object(
            Media, '_provider_delete_copy', autospec=True, side_effect=self._carrier_delete))
        self.startPatcher(patch.object(
            Media, '_fetch_carrier_bytes', autospec=True, side_effect=self._carrier_download))
        self.startPatcher(patch.object(
            type(self.env['ir.cron']), '_commit_progress', autospec=True,
            side_effect=lambda cron, processed=0, **kw: self.events.append('commit') or 60.0))
        self.message = self.env['connect.message'].create({
            'message_sid': 'SM' + 'b' * 32,
            'from_number': '+15551234567',
            'to_number': '+15559876543',
            'body': 'photo',
            'num_media': 1,
        })

    def _carrier_delete(self, media):
        self.events.append('delete')
        self.deleted.append(media.id)
        return True

    def _carrier_download(self, media):
        self.events.append('download')
        if isinstance(self.download, Exception):
            raise self.download
        return self.download

    def _media(self, **values):
        values.setdefault('message_id', self.message.id)
        values.setdefault('media_url', CARRIER + 'ME1')
        values.setdefault('content_type', 'image/png')
        return self.env['connect.message.media'].create(values)

    def _run(self):
        self.env['connect.message.media']._cron_archive_message_media()


@tagged('post_install', '-at_install')
class TestMessageMedia(MediaCase):

    def test_receive_keeps_trusted_items_and_drops_untrusted_ones(self):
        params = {
            'NumMedia': '3',
            'MediaUrl0': CARRIER + 'ME0', 'MediaContentType0': 'image/png',
            'MediaUrl1': 'https://evil.test/ME1', 'MediaContentType1': 'image/png',
            'MediaUrl2': CARRIER + 'ME2', 'MediaContentType2': 'audio/mpeg',
        }
        with self.assertLogs('odoo.addons.connect.models.message_media', 'WARNING') as logs:
            values = self.env['connect.message.media']._receive_media_values(params)
        self.assertEqual(
            [(v['sequence'], v['media_url'], v['content_type']) for v in values],
            [(0, CARRIER + 'ME0', 'image/png'), (2, CARRIER + 'ME2', 'audio/mpeg')])
        self.assertIn('evil.test', logs.output[0])

    def test_receive_values_keep_the_announced_count(self):
        params = {'NumMedia': '2', 'MediaUrl0': 'https://evil.test/a',
                  'MediaUrl1': 'https://evil.test/b', 'MessageSid': 'SM1'}
        with self.assertLogs('odoo.addons.connect.models.message_media', 'WARNING'):
            values = self.env['connect.message'].get_receive_message_values(params)
        self.assertEqual(values['num_media'], 2)
        self.assertEqual(values['media_ids'], [])

    def test_bad_media_count_yields_nothing(self):
        self.assertEqual(
            self.env['connect.message.media']._receive_media_values({'NumMedia': 'x'}), [])

    def test_trusted_media_is_queued_and_nothing_is_fetched(self):
        media = self._media()
        self.assertTrue(media.provider_delete_pending)
        self.assertEqual(self.events, [])

    def test_untrusted_media_is_not_queued(self):
        media = self._media(media_url='https://evil.test/ME1')
        self.assertFalse(media.provider_delete_pending)

    def test_media_kept_at_the_carrier_by_choice_is_not_queued(self):
        self.env['connect.settings'].sudo().set_param('recording_storage', 'twilio')
        media = self._media()
        self.assertFalse(media.provider_delete_pending)

    def test_archive_is_committed_and_verified_before_the_delete(self):
        media = self._media()
        self._run()
        self.assertEqual(base64.b64decode(media.content), PNG)
        self.assertEqual([event for event, _run in groupby(self.events)][:3], ['download', 'commit', 'delete'])
        self.assertEqual(self.deleted, [media.id])
        self.assertTrue(media.provider_deleted_at)
        self.assertFalse(media.provider_delete_pending)

    def test_no_delete_when_the_download_fails(self):
        self.download = ValueError('carrier unreachable')
        media = self._media()
        with self.assertLogs('odoo.addons.connect.models.carrier_copy', 'WARNING'):
            self._run()
        self.assertEqual(self.deleted, [])
        self.assertFalse(media.content)
        self.assertIn('carrier unreachable', media.provider_delete_error)
        self.assertEqual(media.provider_delete_attempts, 1)

    def test_unowned_copy_is_archived_and_never_deleted(self):
        self.owned = False
        media = self._media()
        self._run()
        self.assertEqual(base64.b64decode(media.content), PNG)
        self.assertEqual(self.deleted, [])
        self.assertFalse(media.provider_deleted_at)
        self.assertFalse(media.provider_delete_pending)

    def test_setting_off_still_archives_and_never_deletes(self):
        self.env['connect.settings'].sudo().set_param('delete_provider_media', False)
        media = self._media()
        self._run()
        self.assertEqual(base64.b64decode(media.content), PNG)
        self.assertEqual(self.deleted, [])
        self.assertFalse(media.provider_deleted_at)
        self.assertFalse(media.provider_delete_pending)

    def test_stored_error_keeps_the_host_and_drops_the_signature(self):
        self.download = ValueError(
            'failed https://carrier.test/ME1?X-Amz-Signature=secret and http://other.test/p')
        media = self._media()
        with self.assertLogs('odoo.addons.connect.models.carrier_copy', 'WARNING') as logs:
            self._run()
        self.assertEqual(media.provider_delete_error, 'failed carrier.test and other.test')
        self.assertNotIn('secret', logs.output[0])
        self.assertNotIn('/ME1', logs.output[0])

    def test_announced_type_is_kept_only_when_safe(self):
        self.download = (PNG, 'text/html')
        media = self._media(content_type=False)
        self._run()
        self.assertEqual(media.content_type, 'application/octet-stream')

    def test_message_unlink_removes_the_archived_files(self):
        media = self._media(content=base64.b64encode(PNG))
        self.env.flush_all()
        attachments = self.env['ir.attachment'].sudo().search([
            ('res_model', '=', 'connect.message.media'), ('res_id', '=', media.id),
            ('res_field', '=', 'content')])
        self.assertTrue(attachments)
        self.message.unlink()
        self.assertFalse(media.exists())
        self.assertFalse(attachments.exists())

    def test_neutralized_database_never_deletes(self):
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', True)
        media = self._media()
        self.assertFalse(media.provider_delete_pending)
        media.write({'provider_delete_pending': True})
        self._run()
        self.assertEqual(self.deleted, [])

    def test_widget_points_at_our_route_for_every_type(self):
        cases = {
            'image/png': '<img', 'audio/mpeg': '<audio', 'video/mp4': '<video',
            'application/pdf': 'Download media', 'text/html': 'Download media',
        }
        for content_type, marker in cases.items():
            media = self._media(content_type=content_type)
            self.message.invalidate_recordset(['media_widget'])
            self.assertIn(marker, self.message.media_widget, content_type)
            self.assertIn('/connect/message/media/%d' % media.id, self.message.media_widget)
            self.assertNotIn('carrier.test', self.message.media_widget)
            media.unlink()

    def test_widget_never_inlines_an_unsafe_type(self):
        self._media(content_type='image/svg+xml')
        self.assertNotIn('<img', self.message.media_widget)

    def test_media_without_an_archive_is_proxied_not_stored(self):
        self.env['connect.settings'].sudo().set_param('recording_storage', 'twilio')
        media = self._media()
        self.assertEqual(media._media_bytes(), (PNG, 'image/png'))
        self.assertFalse(media.content)


@tagged('post_install', '-at_install')
class TestMessageMediaRoute(MediaCase, HttpCase):

    def _connect_user(self, login):
        return self.env['res.users'].create({
            'name': login, 'login': login, 'password': login,
            'group_ids': [Command.set([
                self.env.ref('base.group_user').id, self.env.ref('connect.group_user').id])],
        })

    def setUp(self):
        super().setUp()
        self._connect_user('media_owner')
        self.message.sender_user = self.env['res.users'].search([('login', '=', 'media_owner')])
        self._connect_user('media_stranger')
        self.media = self._media(content=base64.b64encode(PNG))
        self.url = '/connect/message/media/%d' % self.media.id

    def test_user_with_access_reads_the_archived_copy(self):
        self.authenticate('media_owner', 'media_owner')
        response = self.url_open(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, PNG)
        self.assertEqual(response.headers['Content-Type'], 'image/png')
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')

    def test_user_without_access_gets_404(self):
        self.authenticate('media_stranger', 'media_stranger')
        self.assertEqual(self.url_open(self.url).status_code, 404)

    def test_unsafe_type_is_sent_as_an_attachment(self):
        self.media.write({'content_type': 'text/html', 'filename': 'page.html'})
        self.authenticate('media_owner', 'media_owner')
        response = self.url_open(self.url)
        self.assertEqual(response.headers['Content-Type'], 'application/octet-stream')
        self.assertIn('attachment', response.headers['Content-Disposition'])
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')

    def test_unknown_media_gets_404(self):
        self.authenticate('media_owner', 'media_owner')
        self.assertEqual(self.url_open('/connect/message/media/999999').status_code, 404)
