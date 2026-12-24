from datetime import timedelta

from odoo import fields
from odoo.tests import tagged

from .common import NotificationTextCase


@tagged('post_install', '-at_install')
class TestCalendarReminders(NotificationTextCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.alice.write({
            'connect_notify_text_calendar': True,
            'tz': 'America/New_York',
        })
        cls.alarm = cls.env['calendar.alarm'].create({
            'name': 'Ten minutes', 'alarm_type': 'email',
            'duration': 10, 'interval': 'minutes',
        })
        # Starts in 5 minutes, so a 10 minute reminder became due 5 minutes ago.
        cls.start = fields.Datetime.now().replace(microsecond=0) + timedelta(minutes=5)
        cls.event = cls.env['calendar.event'].create({
            'name': 'Standup',
            'start': cls.start,
            'stop': cls.start + timedelta(hours=1),
            'location': 'Room 4',
            'alarm_ids': [(6, 0, cls.alarm.ids)],
            'partner_ids': [(6, 0, [cls.alice.partner_id.id, cls.author.partner_id.id])],
        })

    def _run_reminders(self):
        manager = self.env['calendar.alarm_manager'].with_context(
            lastcall=fields.Datetime.now() - timedelta(minutes=30))
        manager._send_reminder()

    def test_reminder_queued_once_with_local_time(self):
        self._run_reminders()
        self._run_reminders()
        rows = self._texts(self.alice)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.kind, 'calendar')
        self.assertEqual(rows.calendar_event_id, self.event)
        local = fields.Datetime.context_timestamp(
            self.env['res.users'].with_context(tz='America/New_York'), self.start)
        self.assertEqual(rows.body, 'Reminder: Standup %s Room 4' % local.strftime('%a %d %b %H:%M'))
        self.assertIn(self.alarm.id, [int(rows.idempotency_key.split('-')[2])])

    def test_user_without_calendar_texts_not_queued(self):
        self.assertFalse(self._texts(self.author))
        self._run_reminders()
        self.assertFalse(self._texts(self.author))

    def test_declined_attendee_not_texted(self):
        self.event.attendee_ids.filtered(
            lambda a: a.partner_id == self.alice.partner_id).state = 'declined'
        self._run_reminders()
        self.assertFalse(self._texts(self.alice))

    def test_notification_type_alarm_also_queues(self):
        self.alarm.alarm_type = 'notification'
        self._run_reminders()
        self.assertEqual(len(self._texts(self.alice)), 1)

    def test_no_location_omitted(self):
        self.event.location = False
        self._run_reminders()
        self.assertFalse(self._texts(self.alice).body.endswith(' '))
        self.assertNotIn('Room 4', self._texts(self.alice).body)
