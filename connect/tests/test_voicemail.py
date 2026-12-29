# -*- coding: utf-8 -*-
"""Voicemail fields and the length limit."""

from odoo.tests import tagged
from .common import ConnectTestCase


@tagged('post_install', '-at_install')
class TestVoicemailComputedFields(ConnectTestCase):
    """Test voicemail-related computed fields on connect.call."""

    def test_call_result_voicemail(self):
        """call_result is 'voicemail' when voicemail_url is set."""
        call = self._create_test_call(direction='incoming', status='no-answer')
        call.voicemail_url = 'https://api.twilio.com/recordings/test.mp3'
        call.invalidate_recordset()

        self.assertEqual(call.call_result, 'voicemail')

    def test_voicemail_icon_present(self):
        """voicemail_icon contains envelope icon when voicemail_url is set."""
        call = self._create_test_call(direction='incoming', status='voicemail')
        call.voicemail_url = 'https://example.com/vm.mp3'
        call.invalidate_recordset()

        self.assertIn('fa-envelope', call.voicemail_icon)

    def test_voicemail_icon_empty(self):
        """voicemail_icon is empty when no voicemail_url."""
        call = self._create_test_call(direction='incoming', status='completed')
        self.assertEqual(call.voicemail_icon, '')

    def test_voicemail_widget_audio_tag(self):
        """voicemail_widget generates <audio> tag when voicemail_url is set."""
        call = self._create_test_call(direction='incoming', status='voicemail')
        call.voicemail_url = 'https://example.com/vm.mp3'
        call.invalidate_recordset()

        self.assertIn('<audio', call.voicemail_widget)

    def test_voicemail_widget_empty(self):
        """voicemail_widget is empty when no voicemail_url."""
        call = self._create_test_call(direction='incoming', status='completed')
        self.assertEqual(call.voicemail_widget, '')


@tagged('post_install', '-at_install')
class TestVoicemailMaxLength(ConnectTestCase):
    """Test voicemail max length setting."""

    def test_voicemail_max_length_setting(self):
        """voicemail_max_length is retrievable from settings."""
        max_len = self.env['connect.settings'].get_param('voicemail_max_length')
        self.assertIsInstance(max_len, int)
        self.assertGreater(max_len, 0)

    def test_voicemail_max_length_default(self):
        """Default voicemail max length is 120 seconds."""
        settings = self.env['connect.settings'].search([], limit=1)
        if not settings:
            settings = self.env['connect.settings'].sudo().create({})
        self.assertEqual(settings.voicemail_max_length, 120)
