# -*- coding: utf-8 -*-
"""Recording sync keeps the timestamps Twilio reports."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestRecordingSync(TransactionCase):

    def setUp(self):
        super().setUp()
        self.account = 'AC' + '1' * 32
        self.leg = 'CA' + '2' * 32
        self.env['connect.settings'].sudo().set_param('account_sid', self.account)
        call = self.env['connect.call'].create({'direction': 'incoming', 'status': 'completed'})
        self.env['connect.channel'].create({
            'call': call.id, 'sid': self.leg, 'twilio_account_sid': self.account,
            'status': 'completed', 'technical_direction': 'inbound'})

    def _twilio_record(self, start_time):
        sid = 'RE' + '3' * 32
        return SimpleNamespace(
            account_sid=self.account,
            sid=sid,
            call_sid=self.leg,
            conference_sid=None,
            media_url='https://api.twilio.com/2010-04-01/Accounts/%s/Recordings/%s' % (self.account, sid),
            encryption_details=None,
            error_code=None,
            channels=2,
            price=None,
            price_unit='USD',
            duration='12',
            source='DialVerb',
            start_time=start_time,
            status='completed',
        )

    def test_aware_start_time_is_stored_as_naive_utc(self):
        """A tz-aware Twilio start time is stored as naive UTC unchanged."""
        data = self.env['connect.recording'].prepare_data(
            self._twilio_record(
                datetime(2026, 10, 3, 22, 14, 51, tzinfo=timezone.utc)
            )
        )
        self.assertEqual(data['start_time'], datetime(2026, 10, 3, 22, 14, 51))

    def test_offset_start_time_is_converted_to_utc(self):
        """A non-UTC aware value is converted to UTC before the tz is dropped."""
        offset = timezone(timedelta(hours=-5))
        data = self.env['connect.recording'].prepare_data(
            self._twilio_record(datetime(2026, 10, 3, 17, 14, 51, tzinfo=offset))
        )
        self.assertEqual(data['start_time'], datetime(2026, 10, 3, 22, 14, 51))

    def test_a_missing_start_time_stays_empty(self):
        """A recording without a start time gets none."""
        data = self.env['connect.recording'].prepare_data(
            self._twilio_record(None)
        )
        self.assertFalse(data['start_time'])
