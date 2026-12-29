# -*- coding: utf-8 -*-
"""Twilio deletes its copy of message media once ours is verified. No HTTP leaves the test."""
import base64
from unittest.mock import MagicMock, patch

from twilio.base.exceptions import TwilioRestException

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

PNG = b'\x89PNG\r\n\x1a\ntwilio-image'
TWILIO_URL = 'https://api.twilio.com/2010-04-01/Accounts/AC1/Messages/MM00000000000000000000000000000001/Media/ME00000000000000000000000000000001'


@tagged('post_install', '-at_install')
class TestTwilioMessageMediaDelete(TransactionCase):

    def setUp(self):
        super().setUp()
        self.client = MagicMock()
        settings = self.env['connect.settings'].sudo()
        settings.set_param('recording_storage', 'odoo_filestore')
        settings.set_param('delete_provider_media', True)
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', False)
        self.startPatcher(patch.object(
            type(self.env['connect.settings']), 'get_client', return_value=self.client))
        self.events = []
        self.startPatcher(patch.object(
            type(self.env['ir.cron']), '_commit_progress', autospec=True,
            side_effect=lambda cron, processed=0, **kw: self.events.append('commit') or 60.0))
        self.message = self.env['connect.message'].create({
            'message_sid': 'MM00000000000000000000000000000001',
            'from_number': '+15551234567',
            'to_number': '+15559876543',
            'num_media': 1,
        })

    def _media(self, url=TWILIO_URL, **values):
        values.setdefault('media_sid', 'ME00000000000000000000000000000001')
        return self.env['connect.message.media'].create(dict(
            values, message_id=self.message.id, media_url=url, content_type='image/png'))

    def _fetch(self, media):
        self.events.append('download')
        return PNG, 'image/png'

    def _run(self):
        with patch.object(type(self.env['connect.message.media']), '_fetch_carrier_bytes',
                          autospec=True, side_effect=self._fetch):
            self.env['connect.message.media']._cron_archive_message_media()

    def _delete(self):
        return self.client.messages.return_value.media.return_value.delete

    def test_twilio_hosts_are_owned_and_lookalikes_are_not(self):
        self.assertTrue(self._media()._provider_owns_copy())
        self.assertTrue(self._media(
            'https://media.dublin.ie1.twilio.com/ME1')._provider_owns_copy())
        for url in ('https://twilio.com.example.test/ME1',
                    'https://bucket.s3.amazonaws.com/ME1', False):
            self.assertFalse(self._media(url)._provider_owns_copy(), url)

    def test_whatsapp_media_off_twilio_hosts_is_archived_not_deleted(self):
        media = self._media('https://whatsapp-media.example.test/ME1')
        with patch.object(type(self.env['connect.settings']), '_is_trusted_media_url',
                          return_value=True):
            media._queue_provider_delete()
            self._run()
        self.assertEqual(base64.b64decode(media.content), PNG)
        self._delete().assert_not_called()
        self.assertFalse(media.provider_deleted_at)
        self.assertFalse(media.provider_delete_pending)

    def test_delete_follows_a_verified_archive(self):
        self._delete().return_value = True
        media = self._media()
        self.assertTrue(media.provider_delete_pending)
        self._run()
        self.assertEqual(base64.b64decode(media.content), PNG)
        self.client.messages.assert_called_once_with(self.message.message_sid)
        self.client.messages.return_value.media.assert_called_once_with(media.media_sid)
        self.assertEqual(self.events[:2], ['download', 'commit'])
        self.assertTrue(media.provider_deleted_at)

    def test_sid_is_read_from_the_url_of_an_older_row(self):
        self._delete().return_value = True
        media = self._media(media_sid=False)
        self.assertTrue(media._provider_delete_copy())
        self.client.messages.return_value.media.assert_called_once_with(
            'ME00000000000000000000000000000001')

    def test_unknown_sid_raises_and_asks_nothing(self):
        media = self._media('https://api.twilio.com/odd/path', media_sid=False)
        with self.assertRaises(UserError):
            media._provider_delete_copy()
        self.client.messages.assert_not_called()

    def test_404_counts_as_deleted(self):
        self._delete().side_effect = TwilioRestException(
            404, '/Media/ME1.json', 'not found', method='DELETE')
        self.assertTrue(self._media()._provider_delete_copy())

    def test_other_errors_raise_and_record_nothing(self):
        self._delete().side_effect = TwilioRestException(
            500, '/Media/ME1.json', 'server error', method='DELETE')
        media = self._media()
        with self.assertLogs('odoo.addons.connect.models.carrier_copy', 'WARNING'):
            self._run()
        self.assertFalse(media.provider_deleted_at)
        self.assertEqual(media.provider_delete_attempts, 1)
        self.assertIn('server error', media.provider_delete_error)

    def test_unconfirmed_delete_is_not_success(self):
        self._delete().return_value = False
        self.assertFalse(self._media()._provider_delete_copy())

    def test_a_404_with_a_mismatched_message_sid_records_nothing(self):
        self._delete().side_effect = TwilioRestException(
            404, '/Media/ME1.json', 'not found', method='DELETE')
        media = self._media(TWILIO_URL.replace('MM00000000000000000000000000000001', 'MMother'))
        with self.assertRaises(UserError):
            media._provider_delete_copy()
        self.client.messages.assert_not_called()
        self.assertFalse(media.provider_deleted_at)

    def test_a_media_sid_that_disagrees_with_the_url_asks_nothing(self):
        media = self._media(media_sid='ME99999999999999999999999999999999')
        with self.assertRaises(UserError):
            media._provider_delete_copy()
        self.client.messages.assert_not_called()

    def test_a_message_without_a_sid_asks_nothing(self):
        media = self._media()
        self.message.message_sid = False
        with self.assertRaises(UserError):
            media._provider_delete_copy()
        self.client.messages.assert_not_called()

    def test_receive_keeps_every_trusted_item_with_its_sid(self):
        base = 'https://api.twilio.com/2010-04-01/Accounts/AC1/Messages/MM1/Media/'
        values = self.env['connect.message.media']._receive_media_values({
            'NumMedia': '2',
            'MediaUrl0': base + 'ME1', 'MediaContentType0': 'image/png',
            'MediaUrl1': base + 'ME2', 'MediaContentType1': 'application/pdf',
        })
        self.assertEqual([v['sequence'] for v in values], [0, 1])
        self.assertEqual([v['media_sid'] for v in values], ['ME1', 'ME2'])
        self.assertEqual([v['content_type'] for v in values], ['image/png', 'application/pdf'])

    def test_credentials_go_only_to_twilio_hosts(self):
        icp = self.env['ir.config_parameter'].sudo()
        icp.set_param('connect_twilio.account_sid', 'ACmedia')
        icp.set_param('connect_twilio.auth_token', 'token')
        response = MagicMock(status_code=200, headers={
            'Content-Type': 'image/png', 'Content-Length': str(len(PNG))})
        response.__enter__.return_value = response
        response.iter_content.return_value = [PNG]
        with patch('odoo.addons.connect.models.media_fetch.requests.get',
                   return_value=response) as get:
            self._media()._fetch_carrier_bytes()
            self.assertEqual(get.call_args.kwargs['auth'], ('ACmedia', 'token'))
            get.reset_mock()
            with self.assertRaises(UserError):
                self._media('https://twilio.com.example.test/ME1')._fetch_carrier_bytes()
            get.assert_not_called()
