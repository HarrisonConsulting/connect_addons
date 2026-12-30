# -*- coding: utf-8 -*-
"""Tests for the legs of a call."""

from odoo.tests import tagged
from .common import ConnectTestCommon


@tagged('post_install', '-at_install')
class TestChannelDisplay(ConnectTestCommon):

    def test_a_number_is_shown_without_its_scheme(self):
        for address, number in (('+15551234567', '+15551234567'), ('whatsapp:+15551234567', '+15551234567'),
                                ('client:12345678', '12345678')):
            leg = self.env['connect.channel'].create({'caller': address, 'called': address})
            self.assertEqual(leg.caller_number, number)

    def test_a_duration_is_shown_in_minutes_and_seconds(self):
        for seconds, shown in ((90, '01:30'), (0, '00:00')):
            self.assertEqual(self.env['connect.channel'].create({'duration': seconds}).duration_human, shown)


@tagged('post_install', '-at_install')
class TestChannelParentLink(ConnectTestCommon):

    def test_duplicate_parent_sids_link_to_the_original_leg(self):
        channel = self.env['connect.channel']
        data = dict(sid='duplicate-parent', caller='101', called='102',
                    technical_direction='inbound', status='ringing')
        first = channel.process_channel_event(data)
        channel.sudo().create(dict(data))
        for late in (False, True):
            child = dict(data, sid='dial-%s' % late, technical_direction='outbound-dial')
            if late:
                channel.process_channel_event(child)
            leg = channel.process_channel_event(dict(child, parent_sid=data['sid']))
            self.assertEqual(leg.parent_channel, first)
