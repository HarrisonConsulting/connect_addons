"""Change and cancellation notices to meeting attendees: who is texted,
when, and that nothing leaves the process (the notices are queued as
sms.sms, never sent here)."""
from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestCalendarNotice(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.company.sudo().sms_provider = 'textable'
        us = cls.env.ref('base.us')
        Partner = cls.env['res.partner']
        cls.partner = Partner.create({
            'name': 'Attending Contact', 'phone': '+1 202 555 0147', 'country_id': us.id})
        cls.declined = Partner.create({
            'name': 'Declining Contact', 'phone': '+1 202 555 0148', 'country_id': us.id})
        cls.no_phone = Partner.create({'name': 'No Phone Contact', 'country_id': us.id})
        cls.partners = cls.partner | cls.declined | cls.no_phone
        start = fields.Datetime.now() + timedelta(days=2)
        cls.event = cls.env['calendar.event'].create({
            'name': 'Site visit',
            'start': start,
            'stop': start + timedelta(hours=1),
            'location': 'Front office',
            'partner_ids': [(6, 0, cls.partners.ids)],
        })
        cls.event.attendee_ids.filtered(
            lambda attendee: attendee.partner_id == cls.declined).state = 'declined'

    def _notices(self):
        return self.env['sms.sms'].sudo().search([('partner_id', 'in', self.partners.ids)])

    def _assert_one_notice(self, notices, text):
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices.partner_id, self.partner)
        self.assertEqual(notices.number, self.partner.phone_sanitized)
        self.assertEqual(notices.state, 'outgoing')
        self.assertEqual(notices.connect_category, 'transactional')
        self.assertEqual(notices.record_company_id, self.company)
        self.assertIn(text, notices.body)
        self.assertIn('Site visit', notices.body)

    def test_a_new_start_texts_attendees_who_have_not_declined(self):
        self.event.write({
            'start': self.event.start + timedelta(hours=3),
            'stop': self.event.stop + timedelta(hours=3)})
        self._assert_one_notice(self._notices(), 'Event updated')

    def test_a_new_location_texts_attendees(self):
        self.event.write({'location': 'Back office'})
        notices = self._notices()
        self._assert_one_notice(notices, 'Event updated')
        self.assertIn('Back office', notices.body)

    def test_a_write_that_changes_nothing_texts_nobody(self):
        self.event.write({
            'start': self.event.start, 'stop': self.event.stop,
            'location': self.event.location})
        self.assertFalse(self._notices())

    def test_a_change_to_another_field_texts_nobody(self):
        self.event.write({'name': 'Renamed site visit', 'description': 'Bring the plans'})
        self.assertFalse(self._notices())

    def test_archiving_texts_a_cancellation_once(self):
        self.event.write({'active': False})
        self._assert_one_notice(self._notices(), 'Event cancelled')
        self.event.write({'active': False})
        self.assertEqual(len(self._notices()), 1, 'An archived event is not cancelled twice')

    def test_deleting_texts_a_cancellation(self):
        self.event.unlink()
        self._assert_one_notice(self._notices(), 'Event cancelled')

    def test_deleting_an_archived_event_texts_nobody_again(self):
        self.event.write({'active': False})
        self.event.unlink()
        self.assertEqual(len(self._notices()), 1)

    def test_a_meeting_in_the_past_texts_nobody(self):
        past = fields.Datetime.now() - timedelta(days=3)
        self.event.write({'start': past, 'stop': past + timedelta(hours=1)})
        self.assertFalse(self._notices())
        self.event.unlink()
        self.assertFalse(self._notices())

    def test_other_sms_providers_are_left_alone(self):
        self.company.sudo().sms_provider = 'iap'
        self.event.write({'location': 'Back office'})
        self.event.write({'active': False})
        self.assertFalse(self._notices())

    def test_calendars_quiet_switches_are_honoured(self):
        for key in ('dont_notify', 'skip_attendee_notification', 'no_mail_to_attendees'):
            with self.subTest(key=key):
                self.event.with_context(**{key: True}).write({'location': 'Room %s' % key})
                self.assertFalse(self._notices())
        self.env['ir.config_parameter'].sudo().set_param('calendar.block_mail', 'True')
        self.event.write({'location': 'Blocked'})
        self.assertFalse(self._notices())

    def test_the_person_making_the_change_is_not_texted(self):
        self.env.user.partner_id.write({
            'phone': '+1 202 555 0150', 'country_id': self.env.ref('base.us').id})
        self.event.write({'partner_ids': [(4, self.env.user.partner_id.id)]})
        self.event.write({'location': 'Back office'})
        self.assertNotIn(self.env.user.partner_id, self.env['sms.sms'].sudo().search([]).partner_id)

    def test_the_organizer_is_not_texted(self):
        organizer = self.env['res.users'].create({
            'name': 'Organizer', 'login': 'cal-sms-organizer', 'group_ids': [
                (6, 0, [self.env.ref('base.group_user').id])],
            'partner_id': self.env['res.partner'].create({
                'name': 'Organizer Contact', 'phone': '+1 202 555 0160',
                'country_id': self.env.ref('base.us').id}).id})
        self.event.write({
            'user_id': organizer.id, 'partner_ids': [(4, organizer.partner_id.id)]})
        self.event.write({'location': 'Back office'})
        self.assertNotIn(organizer.partner_id, self.env['sms.sms'].sudo().search([]).partner_id)
