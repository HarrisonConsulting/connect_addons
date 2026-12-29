from unittest.mock import patch

from markupsafe import Markup
from psycopg2.errors import SerializationFailure

from odoo.tests import tagged

from .common import NotificationTextCase


@tagged('post_install', '-at_install')
class TestQueue(NotificationTextCase):

    def _follow(self, *users):
        self.partner.message_subscribe(partner_ids=[u.partner_id.id for u in users])

    def test_a_conflict_while_queuing_reaches_the_request(self):
        with patch.object(type(self.Text), '_queue_for_message', side_effect=SerializationFailure()), \
                self.assertRaises(SerializationFailure):
            self._post(self.partner)

    def test_never_queues_nothing(self):
        bob = self._user('bob', connect_notify_text='never',
                         connect_notify_text_number='+12025550148')
        self._follow(bob)
        self._post(self.partner, partner_ids=[bob.partner_id.id])
        self.assertFalse(self._texts(bob))

    def test_all_queues_follower_message(self):
        self._follow(self.alice)
        self._post(self.partner, 'Invoice is ready')
        rows = self._texts(self.alice)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.state, 'queued')
        self.assertEqual(rows.kind, 'chatter')
        self.assertEqual(rows.number, '+12025550147')
        self.assertEqual(rows.res_model, 'res.partner')
        self.assertEqual(rows.res_id, self.partner.id)
        self.assertTrue(rows.mail_message_id)

    def test_body_format(self):
        self._follow(self.alice)
        self._post(self.partner, Markup('<p>Invoice\n  is   <b>ready</b></p><p>Pay soon</p>'))
        row = self._texts(self.alice)
        self.assertEqual(
            row.body, 'Author: %s — Invoice is ready Pay soon' % self.partner.display_name)

    def test_body_truncated_with_ellipsis(self):
        self._follow(self.alice)
        self._post(self.partner, 'x' * 800)
        row = self._texts(self.alice)
        self.assertEqual(len(row.body), 300)
        self.assertTrue(row.body.endswith('…'))

    def test_author_excluded(self):
        me = self._user('me', connect_notify_text='all',
                        connect_notify_text_number='+12025550149')
        self._follow(me, self.alice)
        self._post(self.partner, 'Mine', author=me)
        self.assertFalse(self._texts(me))
        self.assertEqual(len(self._texts(self.alice)), 1)

    def test_share_user_excluded(self):
        portal = self._user('portal', connect_notify_text='all',
                            connect_notify_text_number='+12025550150')
        portal.write({'group_ids': [(6, 0, [self.env.ref('base.group_portal').id])]})
        self.assertTrue(portal.share)
        self._follow(portal)
        self._post(self.partner, 'Hello portal')
        self.assertFalse(self._texts(portal))

    def test_no_number_no_text(self):
        bob = self._user('bob2', connect_notify_text='all')
        bob.partner_id.phone = False
        self._follow(bob)
        self._post(self.partner)
        self.assertFalse(self._texts(bob))

    def test_number_falls_back_to_partner_phone(self):
        bob = self._user('bob3', connect_notify_text='all')
        bob.partner_id.phone = '+12025550151'
        self._follow(bob)
        self._post(self.partner)
        self.assertEqual(self._texts(bob).number, '+12025550151')

    def test_direct_mention_vs_follower(self):
        bob = self._user('bob4', connect_notify_text='direct',
                         connect_notify_text_number='+12025550152')
        carol = self._user('carol', connect_notify_text='direct',
                           connect_notify_text_number='+12025550153')
        self._follow(bob, carol)
        self._post(self.partner, 'Carol, please look', partner_ids=[carol.partner_id.id])
        self.assertFalse(self._texts(bob), 'a plain follower is not texted under direct')
        self.assertEqual(len(self._texts(carol)), 1)

    def test_direct_channel_message(self):
        bob = self._user('bob5', connect_notify_text='direct',
                         connect_notify_text_number='+12025550154')
        channel = self.env['discuss.channel'].with_user(self.author).create({
            'name': 'dm', 'channel_type': 'chat',
            'channel_member_ids': [(0, 0, {'partner_id': bob.partner_id.id})],
        })
        self._post(channel, 'Are you there?')
        row = self._texts(bob)
        self.assertEqual(len(row), 1)
        self.assertEqual(row.body, 'Author: Are you there?')
        self.assertEqual(row.res_model, 'discuss.channel')
        self.assertFalse(self._texts(self.author))

    def test_group_channel_not_texted_under_direct(self):
        bob = self._user('bob6', connect_notify_text='direct',
                         connect_notify_text_number='+12025550155')
        channel = self.env['discuss.channel'].with_user(self.author).create({
            'name': 'team', 'channel_type': 'group',
            'channel_member_ids': [(0, 0, {'partner_id': bob.partner_id.id})],
        })
        self._post(channel, 'Team news')
        self.assertFalse(self._texts(bob))

    def test_tracking_note_without_body_not_texted(self):
        self._follow(self.alice)
        self.partner.message_post(
            body='', message_type='notification', author_id=self.author.partner_id.id,
            subtype_xmlid='mail.mt_note')
        self.assertFalse(self._texts(self.alice))

    def test_sms_and_user_notification_types_not_texted(self):
        rdata = [{'id': self.alice.partner_id.id}]
        for message_type in ('sms', 'user_notification'):
            message = self.env['mail.message'].create({
                'model': 'res.partner', 'res_id': self.partner.id,
                'body': 'Loop %s' % message_type, 'message_type': message_type,
                'author_id': self.author.partner_id.id,
            })
            self.Text._queue_for_message(self.partner, message, {}, rdata)
        self.assertFalse(self._texts(self.alice))

    def test_queueing_failure_does_not_break_posting(self):
        from unittest.mock import patch
        self._follow(self.alice)
        with patch.object(self.registry['connect.notification.text'], '_queue',
                          side_effect=RuntimeError('boom')), \
                self.assertLogs('odoo.addons.connect_notifications.models.mail_thread', 'ERROR'):
            message = self._post(self.partner, 'Still posts')
        self.assertTrue(message.id)
        self.assertFalse(self._texts(self.alice))

    def test_same_message_queues_once(self):
        self._follow(self.alice)
        message = self._post(self.partner, 'Once')
        rdata = [{'id': self.alice.partner_id.id}]
        self.Text._queue_for_message(self.partner, message, {}, rdata)
        self.assertEqual(len(self._texts(self.alice)), 1)

    def test_preferences_self_writeable_by_internal_user(self):
        user = self._user('pref')
        user.with_user(user).write({
            'connect_notify_text': 'direct',
            'connect_notify_text_number': '+12025550156',
            'connect_notify_text_calendar': True,
        })
        self.assertEqual(user.connect_notify_text, 'direct')
        self.assertTrue(user.connect_notify_text_calendar)
        self.assertEqual(user.with_user(user).connect_notify_text_number, '+12025550156')
        for name in ('connect_notify_text', 'connect_notify_text_number',
                     'connect_notify_text_calendar'):
            self.assertIn(name, user.SELF_READABLE_FIELDS)
            self.assertIn(name, user.SELF_WRITEABLE_FIELDS)
