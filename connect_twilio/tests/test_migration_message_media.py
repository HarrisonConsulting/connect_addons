# -*- coding: utf-8 -*-
"""Old message media shapes become connect.message.media rows served from our own route.

The real Twilio trust override decides which URLs are lifted, as it does when the
migration runs after every module has loaded.
"""

import importlib.util

from odoo.tests import TransactionCase, tagged
from odoo.tools import file_path
from odoo.tools.sql import column_exists

CARRIER = 'https://media.twilio.com/'


def _migration():
    path = file_path('connect/migrations/19.0.4.7.0/end-migration.py')
    spec = importlib.util.spec_from_file_location('connect_message_media_migration', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged('post_install', '-at_install')
class TestMigrationMessageMedia(TransactionCase):

    def setUp(self):
        super().setUp()
        self.migration = _migration()
        settings = self.env['connect.settings'].sudo()
        settings.set_param('recording_storage', 'odoo_filestore')
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', False)
        cr = self.env.cr
        for column in ('media_url', 'media_content_type'):
            if not column_exists(cr, 'connect_message', column):
                cr.execute('ALTER TABLE connect_message ADD COLUMN %s varchar' % column)
        self.serial = 0

    def _message(self, **values):
        self.serial += 1
        values.setdefault('message_sid', 'SM%032d' % self.serial)
        values.setdefault('from_number', '+15551234567')
        values.setdefault('to_number', '+15559876543')
        return self.env['connect.message'].create(values)

    def _migrate(self):
        self.env.flush_all()
        self.migration.migrate(self.env.cr, '19.0.4.6.23')
        self.env.invalidate_all()

    def test_single_media_columns_become_a_row_and_are_dropped(self):
        message = self._message(body='look')
        self.env.flush_all()
        self.env.cr.execute(
            'UPDATE connect_message SET media_url = %s, media_content_type = %s WHERE id = %s',
            [CARRIER + 'ME1', 'image/jpeg', message.id])
        self._migrate()
        self.assertEqual(
            [(m.media_url, m.content_type, m.sequence) for m in message.media_ids],
            [(CARRIER + 'ME1', 'image/jpeg', 0)])
        self.assertTrue(message.media_ids.provider_delete_pending)
        for column in ('media_url', 'media_content_type'):
            self.assertFalse(column_exists(self.env.cr, 'connect_message', column))

    def test_image_tag_in_the_body_becomes_a_row(self):
        message = self._message(body='<img src="%sME2" style="x"/> hello' % CARRIER)
        self._migrate()
        self.assertEqual(message.body, 'hello')
        self.assertEqual(message.media_ids.mapped('media_url'), [CARRIER + 'ME2'])
        self.assertFalse(message.media_ids.content_type)
        self.assertGreaterEqual(message.num_media, 1)
        self.assertEqual(message.message_type, 'mms')

    def test_whatsapp_row_keeps_its_message_type(self):
        message = self._message(body='<img src="%sME8"/> hi' % CARRIER, message_type='WhatsApp')
        self._migrate()
        self.assertEqual(message.media_ids.mapped('media_url'), [CARRIER + 'ME8'])
        self.assertEqual(message.message_type, 'WhatsApp')

    def test_anchor_in_the_body_becomes_a_row(self):
        message = self._message(body='see <a href="%sME3">file</a>' % CARRIER)
        self._migrate()
        self.assertEqual(message.body, 'see')
        self.assertEqual(message.media_ids.mapped('media_url'), [CARRIER + 'ME3'])

    def test_untrusted_link_in_the_body_is_left_as_text(self):
        body = 'see <a href="https://evil.test/x">here</a>'
        message = self._message(body=body)
        self._migrate()
        self.assertEqual(message.body, body)
        self.assertFalse(message.media_ids)

    def test_existing_media_row_is_not_duplicated(self):
        message = self._message(body='<img src="%sME4"/>' % CARRIER)
        self.env['connect.message.media'].create({
            'message_id': message.id, 'media_url': CARRIER + 'ME4', 'content_type': 'image/png'})
        self._migrate()
        self.assertEqual(len(message.media_ids), 1)
        self.assertEqual(message.media_ids.content_type, 'image/png')

    def test_chatter_post_points_at_our_route(self):
        message = self._message(body='x')
        media = self.env['connect.message.media'].create({
            'message_id': message.id, 'media_url': CARRIER + 'ME5', 'content_type': 'image/png'})
        post = self.env['mail.message'].create({
            'model': 'res.partner', 'res_id': self.env.user.partner_id.id,
            'body': '<p><img src="%sME5"/></p>' % CARRIER, 'message_type': 'comment',
        })
        self._migrate()
        self.assertIn('/connect/message/media/%d' % media.id, post.body)
        self.assertNotIn('twilio.com', post.body)

    def test_a_second_run_changes_nothing(self):
        message = self._message(body='<img src="%sME6"/> hi' % CARRIER)
        self._migrate()
        snapshot = (message.body, message.num_media, message.media_ids.ids)
        self._migrate()
        self.assertEqual((message.body, message.num_media, message.media_ids.ids), snapshot)

    def test_delete_setting_follows_neutralization(self):
        settings = self.env['connect.settings'].sudo()
        self._migrate()
        self.assertTrue(settings.get_param('delete_provider_media'))
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', True)
        self._migrate()
        self.assertFalse(settings.get_param('delete_provider_media'))
        self.assertFalse(self.env['connect.message.media'].create({
            'message_id': self._message(body='n').id, 'media_url': CARRIER + 'ME7',
        }).provider_delete_pending)
