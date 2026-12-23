# -*- coding: utf-8 -*-
"""Tests for connect.message model."""

from unittest.mock import patch

from odoo import Command
from odoo.tests import tagged
from .common import ConnectTestCase

TRUSTED = 'https://carrier.test/'


@tagged('post_install', '-at_install')
class TestMessage(ConnectTestCase):
    """Test connect.message model CRUD, computed fields, and data handling."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Message = cls.env['connect.message']
        cls.base_vals = {
            'message_sid': 'SM' + 'a' * 32,
            'from_number': '+15551234567',
            'to_number': '+15559876543',
            'body': 'Hello from test',
        }

    # ------------------------------------------------------------------
    # Contact resolution
    # ------------------------------------------------------------------

    def test_message_partner_prefers_source_then_reply_then_lookup(self):
        """The source record decides first, the answered text second, the number last."""
        Partner = self.env['res.partner']
        phone = '+15550101010'
        ann = Partner.create({'name': 'Ann Shared', 'phone': phone})
        bob = Partner.create({'name': 'Bob Shared', 'phone': phone})
        solo = Partner.create({'name': 'Solo Line', 'phone': '+15550202020'})
        answered = self.Message.create(dict(self.base_vals, partner=bob.id))
        self.assertFalse(Partner.get_partner_by_number(phone))

        resolve = self.Message._message_partner
        self.assertEqual(
            resolve(phone, 'res.partner', ann.id, reply_to=answered), ann,
            'the contact the text was sent from outranks the answered text')
        self.assertEqual(
            resolve(solo.phone, 'res.partner', ann.id), ann,
            'the contact the text was sent from is the contact, whatever the number')
        self.assertEqual(
            resolve(phone, reply_to=answered), bob,
            'a reply takes the contact of the text it answers')
        self.assertFalse(
            resolve(phone), 'an ambiguous number alone names no one')
        self.assertEqual(
            resolve(solo.phone), solo, 'a number held by one contact still resolves')
        self.assertEqual(
            resolve('+15550303030', 'res.partner', ann.id), ann,
            'the source contact is kept when the number matches nobody')

    def test_message_partner_source_gone_falls_back_to_lookup(self):
        """A source record that was deleted no longer decides."""
        Partner = self.env['res.partner']
        solo = Partner.create({'name': 'Solo Line', 'phone': '+15550202020'})
        gone = Partner.create({'name': 'Gone Contact'})
        gone_id = gone.id
        gone.unlink()
        self.assertEqual(
            self.Message._message_partner(solo.phone, 'res.partner', gone_id), solo)

    def test_message_partner_other_source_picks_number_holder_among_its_people(self):
        """A record other than a contact answers with the person who holds the number."""
        Partner = self.env['res.partner']
        phone = '+15550404040'
        household = Partner.create({'name': 'Household'})
        ann = Partner.create({'name': 'Ann Home', 'phone': phone, 'parent_id': household.id})
        Partner.create({'name': 'Bob Home', 'phone': '+15550505050', 'parent_id': household.id})
        Partner.create({'name': 'Carl Elsewhere', 'phone': phone})
        user = self.env['res.users'].create({
            'name': 'Household User', 'login': 'household_user',
            'partner_id': household.id})
        self.assertFalse(Partner.get_partner_by_number(phone))

        resolve = self.Message._message_partner
        self.assertEqual(
            resolve(phone, 'res.users', user.id), ann,
            'the holder among the source contact and its people wins a shared number')
        self.assertEqual(
            resolve('+15550606060', 'res.users', user.id), household,
            'the source contact answers when nobody holds the number')
        Partner.create({'name': 'Ann Twin', 'phone': phone, 'parent_id': household.id})
        self.assertEqual(
            resolve(phone, 'res.users', user.id), household,
            'two holders among the source people are not picked arbitrarily')

    def test_new_contact_for_a_number_nobody_holds(self):
        """A text from an unknown number makes its contact; a second text finds it."""
        Partner = self.env['res.partner']
        message = self.Message.create(dict(self.base_vals, from_number='+15550707070'))
        created = Partner.create_record_from_message(message)
        self.assertEqual((created.name, created.phone), ('+15550707070', '+15550707070'))
        self.assertEqual(Partner.create_record_from_message(message), created)

    def test_message_contact_is_kept_for_a_shared_number(self):
        """The contact a text already has is its contact, though the number is shared."""
        Partner = self.env['res.partner']
        phone = '+15550808080'
        ann = Partner.create({'name': 'Ann Shared', 'phone': phone})
        Partner.create({'name': 'Bob Shared', 'phone': phone})
        message = self.Message.create(
            dict(self.base_vals, from_number=phone, partner=ann.id))
        self.assertEqual(Partner.create_record_from_message(message), ann)

    def test_shared_number_without_contact_links_nobody(self):
        """No contact is made for a number its holders already share."""
        Partner = self.env['res.partner']
        phone = '+15550909090'
        Partner.create([
            {'name': 'Ann Shared', 'phone': phone},
            {'name': 'Bob Shared', 'phone': phone},
        ])
        count = Partner.search_count([])
        message = self.Message.create(dict(self.base_vals, from_number=phone))
        self.assertFalse(Partner.create_record_from_message(message))
        self.assertEqual(Partner.search_count([]), count)

    # ------------------------------------------------------------------
    # Message CRUD
    # ------------------------------------------------------------------

    def test_message_create_basic(self):
        """Create a message with minimal required fields."""
        msg = self.Message.create(self.base_vals)
        self.assertTrue(msg.id)
        self.assertEqual(msg.message_sid, self.base_vals['message_sid'])
        self.assertEqual(msg.from_number, '+15551234567')
        self.assertEqual(msg.to_number, '+15559876543')
        self.assertEqual(msg.body, 'Hello from test')

    def test_message_create_with_partner(self):
        """Partner is linked correctly when provided."""
        vals = dict(self.base_vals, partner=self.partner_1.id)
        msg = self.Message.create(vals)
        self.assertEqual(msg.partner, self.partner_1)

    # ------------------------------------------------------------------
    # Direction computation
    # ------------------------------------------------------------------

    def test_direction_outgoing_with_sender_user(self):
        """Message with sender_user set is computed as outgoing."""
        vals = dict(self.base_vals, sender_user=self.env.user.id)
        msg = self.Message.create(vals)
        self.assertEqual(msg.direction, 'outgoing')

    def test_direction_incoming_received_status(self):
        """Message with status='received' is computed as incoming."""
        vals = dict(self.base_vals, status='received')
        msg = self.Message.sudo().create(vals)
        self.assertEqual(msg.direction, 'incoming')

    def test_direction_incoming_no_sender(self):
        """Message without sender_user and not 'received' falls back to
        number matching logic -- with no matching connect.number records
        the from_number is not ours, so direction should be incoming."""
        vals = dict(self.base_vals, status='queued')
        msg = self.Message.sudo().create(vals)
        # No connect.number records match from_number, so treated as incoming
        self.assertEqual(msg.direction, 'incoming')

    def test_direction_reads_own_lines_once_and_follows_the_sender_number(self):
        """Own lines are read once per batch, and a changed sender recomputes."""
        own, other = '+12025550183', '+12025550184'
        values = {'from_number': own, 'to_number': other, 'status': 'sent'}
        with patch.object(type(self.Message), '_own_lines', return_value={own: 'test'}) as lines:
            rows = self.Message.sudo().create([
                values, dict(values, from_number=other), dict(values, status='received'),
                dict(values, from_number=other, sender_user=self.env.user.id),
            ])
            self.assertEqual(rows.mapped('direction'), ['outgoing', 'incoming', 'incoming', 'outgoing'])
            # Recompute alone: other modules read the lines when a row is made.
            lines.reset_mock()
            self.env.add_to_compute(self.Message._fields['direction'], rows)
            rows.flush_recordset(['direction'])
            lines.assert_called_once()
            rows[1].from_number = own
            self.assertEqual(rows[1].direction, 'outgoing')

    # ------------------------------------------------------------------
    # Media widget
    # ------------------------------------------------------------------

    def _trust_test_provider(self):
        """A test provider that admits only carrier.test, as an installed provider would."""
        settings = type(self.env['connect.settings'])
        return patch.object(
            settings, '_is_trusted_media_url', autospec=True,
            side_effect=lambda rec, url: (url or '').startswith(TRUSTED))

    def _message_with_media(self, media_url, content_type):
        msg = self.Message.create(self.base_vals)
        media = self.env['connect.message.media'].create({
            'message_id': msg.id,
            'media_url': media_url,
            'content_type': content_type,
        })
        return msg, media

    def test_media_widget_image(self):
        """Image media type produces an <img> that points at our own route."""
        msg, media = self._message_with_media('https://example.com/photo.jpg', 'image/jpeg')
        self.assertIn('<img', msg.media_widget)
        self.assertIn('/connect/message/media/%d' % media.id, msg.media_widget)
        self.assertNotIn('example.com', msg.media_widget)

    def test_media_widget_audio(self):
        """Audio media type produces an <audio> tag on our own route."""
        msg, media = self._message_with_media('https://example.com/clip.mp3', 'audio/mpeg')
        self.assertIn('<audio', msg.media_widget)
        self.assertIn('controls', msg.media_widget)
        self.assertIn('/connect/message/media/%d' % media.id, msg.media_widget)
        self.assertNotIn('example.com', msg.media_widget)

    def test_media_widget_video(self):
        """Video media type produces a <video> tag on our own route."""
        msg, media = self._message_with_media('https://example.com/movie.mp4', 'video/mp4')
        self.assertIn('<video', msg.media_widget)
        self.assertIn('controls', msg.media_widget)
        self.assertIn('/connect/message/media/%d' % media.id, msg.media_widget)
        self.assertNotIn('example.com', msg.media_widget)

    def test_media_widget_other(self):
        """Non-image/audio/video media produces a download link."""
        msg, media = self._message_with_media('https://example.com/doc.pdf', 'application/pdf')
        self.assertIn('<a', msg.media_widget)
        self.assertIn('Download media', msg.media_widget)
        self.assertIn('/connect/message/media/%d' % media.id, msg.media_widget)

    def test_media_widget_svg_is_a_download(self):
        """SVG can carry script, so it is a link and never an <img>."""
        msg, media = self._message_with_media('https://example.com/x.svg', 'image/svg+xml')
        self.assertNotIn('<img', msg.media_widget)
        self.assertIn('Download media', msg.media_widget)

    def test_media_widget_no_media(self):
        """A message with no media produces an empty widget."""
        msg = self.Message.create(self.base_vals)
        self.assertFalse(msg.media_widget)

    # ------------------------------------------------------------------
    # Status and error tracking
    # ------------------------------------------------------------------

    def test_message_default_status(self):
        """Default status for a new message is 'draft'."""
        msg = self.Message.create(self.base_vals)
        self.assertEqual(msg.status, 'draft')

    def test_message_with_error(self):
        """Error fields are stored correctly."""
        vals = dict(
            self.base_vals,
            has_error=True,
            error_code='30007',
            error_message='Message filtering',
        )
        msg = self.Message.sudo().create(vals)
        self.assertTrue(msg.has_error)
        self.assertEqual(msg.error_code, '30007')
        self.assertEqual(msg.error_message, 'Message filtering')

    # ------------------------------------------------------------------
    # Computed name
    # ------------------------------------------------------------------

    def test_compute_name_with_date(self):
        """Name includes message_type, formatted number, and date."""
        msg = self.Message.create(self.base_vals)
        # create() auto-sets message_type to 'sms' when num_media == 0
        self.assertIn('sms', msg.name)
        self.assertIn('from', msg.name)

    def test_message_type_auto_sms(self):
        """Message with num_media=0 gets message_type 'sms'."""
        msg = self.Message.create(self.base_vals)
        self.assertEqual(msg.message_type, 'sms')

    def test_message_type_auto_mms(self):
        """Message with num_media>0 gets message_type 'mms'."""
        vals = dict(self.base_vals, num_media=1)
        msg = self.Message.create(vals)
        self.assertEqual(msg.message_type, 'mms')

    # ------------------------------------------------------------------
    # Receive message values helper
    # ------------------------------------------------------------------

    def test_get_receive_message_values(self):
        """get_receive_message_values extracts expected keys from params."""
        msg = self.Message.create(self.base_vals)
        params = {
            'MessageSid': 'SM123',
            'From': '+15551112222',
            'To': '+15553334444',
            'Body': 'Test body',
            'NumMedia': '2',
            'FromCity': 'Denver',
            'FromState': 'CO',
            'FromZip': '80202',
            'FromCountry': 'US',
            'SmsStatus': 'received',
            'MediaContentType0': 'image/png',
            'MediaUrl0': TRUSTED + 'img.png',
        }
        with self._trust_test_provider():
            vals = msg.get_receive_message_values(params)
        self.assertEqual(vals['message_sid'], 'SM123')
        self.assertEqual(vals['from_number'], '+15551112222')
        self.assertEqual(vals['to_number'], '+15553334444')
        self.assertEqual(vals['body'], 'Test body')
        self.assertEqual(vals['num_media'], 2)
        self.assertEqual(vals['from_city'], 'Denver')
        self.assertEqual(vals['from_state'], 'CO')
        self.assertEqual(vals['from_zip'], '80202')
        self.assertEqual(vals['from_country'], 'US')
        self.assertEqual(vals['status'], 'received')
        self.assertEqual(
            vals['media_ids'],
            [Command.create({
                'sequence': 0, 'media_url': TRUSTED + 'img.png', 'content_type': 'image/png'})])

    def test_get_receive_message_values_drops_an_untrusted_host(self):
        """Media on a host no provider admits is dropped; the count stays."""
        msg = self.Message.create(self.base_vals)
        params = {
            'NumMedia': '2',
            'MediaContentType0': 'image/png', 'MediaUrl0': 'https://example.com/img.png',
            'MediaContentType1': 'image/png', 'MediaUrl1': TRUSTED + 'ok.png',
        }
        with self._trust_test_provider(), \
                self.assertLogs('odoo.addons.connect.models.message_media', 'WARNING') as logs:
            vals = msg.get_receive_message_values(params)
        self.assertEqual(vals['num_media'], 2)
        self.assertEqual(
            [command[2]['media_url'] for command in vals['media_ids']], [TRUSTED + 'ok.png'])
        self.assertIn('example.com', logs.output[0])
