# -*- coding: utf-8 -*-
"""Call park over Twilio conferences."""

from datetime import timedelta
from unittest.mock import patch, MagicMock, PropertyMock

from odoo import fields
from odoo.tests import tagged
from odoo.tools import mute_logger
from odoo.addons.connect.tests.common import ConnectTestCase


class TwilioParkCase(ConnectTestCase):

    def setUp(self):
        super().setUp()
        patcher = patch.object(
            type(self.env['connect.park_slot']), '_carrier_provider',
            return_value='twilio')
        patcher.start()
        self.addCleanup(patcher.stop)


@tagged('post_install', '-at_install')
class TestParkCall(TwilioParkCase):
    """Test park_call workflow."""

    def _make_channels(self, call):
        """Create user and other-party channels for a call."""
        user_ch = self.env['connect.channel'].create({
            'call': call.id,
            'sid': 'CAuser' + 'u' * 28,
            'caller': call.called,
            'called': call.caller,
            'status': 'in-progress',
            'technical_direction': 'outbound-api',
        })
        other_ch = self.env['connect.channel'].create({
            'call': call.id,
            'sid': 'CAother' + 'o' * 27,
            'caller': call.caller,
            'called': call.called,
            'status': 'in-progress',
            'technical_direction': 'inbound',
        })
        return user_ch, other_ch

    def test_park_call_success(self):
        """Successfully parking a call creates/updates slot and returns success."""
        ParkSlot = self.env['connect.park_slot']
        call = self._create_test_call(direction='incoming', status='in-progress')
        user_ch, other_ch = self._make_channels(call)

        with self.mockTwilioClient(), \
             patch.object(
                 self.env['connect.call'].__class__, '_find_call_channels',
                 return_value=(call, user_ch, other_ch),
             ), \
             patch.object(
                 self.env['connect.settings'].__class__, 'connect_reload_view',
             ):
            result = ParkSlot.park_call('CAxxx', '1')

        self.assertTrue(result['success'])
        self.assertEqual(result['slot'], 1)
        slot = ParkSlot.search([('name', '=', 1)], limit=1)
        self.assertTrue(slot.exists())
        self.assertEqual(slot.call.id, call.id)
        self.assertEqual(slot.caller_channel_sid, other_ch.sid)
        self.assertEqual(slot.conference_name, 'park-1')
        self.assertEqual(slot.parked_by.id, self.env.user.id)

    def _parked_twiml(self, slot_number, default_url):
        """The TwiML a parked caller's leg is moved onto, with no Park Hold
        Music and `default_url` as the Default Hold Music URL."""
        self.env['connect.settings'].sudo().set_param('park_hold_music_audio_id', False)
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.default_hold_music_url', default_url)
        call = self._create_test_call(direction='incoming', status='in-progress')
        user_ch, other_ch = self._make_channels(call)
        mock_client = MagicMock()
        with patch.object(
            self.env['connect.settings'].__class__, 'get_client',
            return_value=mock_client,
        ), patch.object(
            self.env['connect.call'].__class__, '_find_call_channels',
            return_value=(call, user_ch, other_ch),
        ), patch.object(
            self.env['connect.settings'].__class__, 'connect_reload_view',
        ):
            result = self.env['connect.park_slot'].park_call('CAxxx', str(slot_number))
        self.assertTrue(result['success'])
        mock_client.calls.assert_called_once_with(other_ch.sid)
        return mock_client.calls.return_value.update.call_args.kwargs['twiml']

    def test_park_call_waits_on_the_default_hold_music(self):
        twiml = self._parked_twiml(2, 'https://hold.example/default.mp3')
        self.assertIn('waitUrl="https://hold.example/default.mp3"', twiml)
        self.assertIn('waitMethod="GET"', twiml)

    def test_park_call_without_hold_music_leaves_twilio_its_own(self):
        twiml = self._parked_twiml(3, '')
        self.assertIn('park-3', twiml)
        self.assertNotIn('waitUrl', twiml)
        self.assertNotIn('waitMethod', twiml)

    @mute_logger('odoo.addons.connect_pbx.models.park_slot')
    def test_park_call_twilio_error(self):
        """Returns error when Twilio API call raises an exception."""
        ParkSlot = self.env['connect.park_slot']
        call = self._create_test_call(direction='incoming', status='in-progress')
        user_ch, other_ch = self._make_channels(call)

        mock_client = MagicMock()
        mock_client.calls.return_value.update.side_effect = Exception('Twilio API error')

        with patch.object(
            self.env['connect.settings'].__class__, 'get_client',
            return_value=mock_client,
        ), patch.object(
            self.env['connect.call'].__class__, '_find_call_channels',
            return_value=(call, user_ch, other_ch),
        ):
            result = ParkSlot.park_call('CAxxx', '4')

        self.assertFalse(result['success'])
        self.assertIn('Twilio API error', result['error'])

    def test_park_call_survives_rejected_hangup_of_our_leg(self):
        """Twilio rejecting a hangup of our (already ended) leg must not
        leave the parked caller in a room no slot points to."""
        from twilio.base.exceptions import TwilioRestException
        ParkSlot = self.env['connect.park_slot']
        call = self._create_test_call(direction='incoming', status='in-progress')
        user_ch, other_ch = self._make_channels(call)

        def _calls(sid):
            leg = MagicMock()
            if sid == user_ch.sid:
                leg.update.side_effect = TwilioRestException(
                    status=400, uri='', code=21220)
            return leg

        mock_client = MagicMock()
        mock_client.calls.side_effect = _calls

        with patch.object(
            self.env['connect.settings'].__class__, 'get_client',
            return_value=mock_client,
        ), patch.object(
            self.env['connect.call'].__class__, '_find_call_channels',
            return_value=(call, user_ch, other_ch),
        ), patch.object(
            self.env['connect.settings'].__class__, 'connect_reload_view',
        ):
            result = ParkSlot.park_call('CAxxx', '8')

        self.assertTrue(result['success'])
        slot = ParkSlot.search([('name', '=', 8)], limit=1)
        self.assertEqual(slot.call.id, call.id)
        self.assertEqual(slot.caller_channel_sid, other_ch.sid)
        self.assertEqual(slot.conference_name, 'park-8')


@tagged('post_install', '-at_install')
class TestUnparkCall(TwilioParkCase):
    """Test unpark_call workflow."""

    def _park_slot(self, slot_number, call=None):
        """Helper to occupy a park slot."""
        if not call:
            call = self._create_test_call(direction='incoming', status='in-progress')
        return self._ensure_park_slot(
            slot_number,
            call=call.id,
            caller_channel_sid='CAparked' + 'p' * 26,
            conference_name=f'park-{slot_number}',
            parked_by=self.env.user.id,
        ), call

    def test_unpark_call_success(self):
        """Successfully unparking clears the slot and returns success."""
        ParkSlot = self.env['connect.park_slot']
        slot, call = self._park_slot(1)

        mock_connect_user = MagicMock()
        mock_connect_user.__bool__ = lambda s: True
        mock_connect_user.get_client_identity.return_value = 'agent@test.sip.twilio.com'
        mock_callerid = MagicMock()
        mock_callerid.number = '+15550001111'
        mock_connect_user.outgoing_callerid = mock_callerid

        with self.mockTwilioClient(), \
             patch.object(
                 type(self.env.user), 'connect_user',
                 new_callable=PropertyMock,
                 return_value=mock_connect_user,
             ), \
             patch.object(
                 self.env['connect.settings'].__class__, 'get_param',
                 return_value='https://test.example.com',
             ), \
             patch.object(
                 self.env['connect.settings'].__class__, 'connect_reload_view',
             ):
            result = ParkSlot.unpark_call('1')

        self.assertTrue(result['success'])
        # Slot should be cleared
        self.assertFalse(slot.call)
        self.assertFalse(slot.caller_channel_sid)
        self.assertFalse(slot.conference_name)

    def test_unpark_call_no_callerid(self):
        """Returns error when user has no outgoing caller ID and no default."""
        ParkSlot = self.env['connect.park_slot']
        self._park_slot(6)

        mock_connect_user = MagicMock()
        mock_connect_user.__bool__ = lambda s: True
        mock_connect_user.outgoing_callerid = None

        with patch.object(
            type(self.env.user), 'connect_user',
            new_callable=PropertyMock,
            return_value=mock_connect_user,
        ), patch.object(
            self.env['connect.twilio.outgoing_callerid'].__class__, 'search',
            return_value=self.env['connect.twilio.outgoing_callerid'],
        ):
            result = ParkSlot.unpark_call('6')

        self.assertFalse(result['success'])
        self.assertEqual(result['error'], 'No caller ID available')


@tagged('post_install', '-at_install')
class TestCheckParkTimeouts(TwilioParkCase):
    """Test check_park_timeouts cron method."""

    def _park_slot_timed(self, slot_number, seconds_ago):
        """Helper to create a slot parked N seconds ago.

        Reuses an existing slot with the same number if present (from init()),
        otherwise creates a new one.
        """
        call = self._create_test_call(direction='incoming', status='in-progress')
        parked_at = fields.Datetime.now() - timedelta(seconds=seconds_ago)
        ParkSlot = self.env['connect.park_slot']
        existing = ParkSlot.search([('name', '=', slot_number)], limit=1)
        if existing:
            existing.write({
                'call': call.id,
                'caller_channel_sid': 'CAparked' + 'p' * 26,
                'conference_name': f'park-{slot_number}',
                'parked_by': self.env.user.id,
                'parked_at': parked_at,
            })
            return existing, call
        return ParkSlot.create({
            'name': slot_number,
            'call': call.id,
            'caller_channel_sid': 'CAparked' + 'p' * 26,
            'conference_name': f'park-{slot_number}',
            'parked_by': self.env.user.id,
            'parked_at': parked_at,
        }), call

    def test_timeout_clears_slot(self):
        """Timed-out slot gets cleared."""
        ParkSlot = self.env['connect.park_slot']
        slot, call = self._park_slot_timed(1, 400)

        mock_connect_user = MagicMock()
        mock_connect_user.__bool__ = lambda s: True
        mock_connect_user.get_client_identity.return_value = 'agent@test.sip.twilio.com'
        mock_callerid = MagicMock()
        mock_callerid.number = '+15550001111'
        mock_connect_user.outgoing_callerid = mock_callerid

        def get_param_side_effect(param, default=False):
            if param == 'park_timeout':
                return 300
            if param == 'api_url':
                return 'https://test.example.com'
            if param == 'twilio_edge':
                return 'ashburn'
            return default

        with self.mockTwilioClient(), \
             patch.object(
                 self.env['connect.settings'].__class__, 'get_param',
                 side_effect=get_param_side_effect,
             ), \
             patch.object(
                 type(self.env.user), 'connect_user',
                 new_callable=PropertyMock,
                 return_value=mock_connect_user,
             ), \
             patch.object(
                 self.env['connect.settings'].__class__, 'connect_reload_view',
             ):
            ParkSlot.check_park_timeouts()

        # Slot should be cleared
        self.assertFalse(slot.call)
        self.assertFalse(slot.caller_channel_sid)


@tagged('post_install', '-at_install')
class TestParkCarrier(ConnectTestCase):
    """A slot parks on the carrier holding its call, whatever the
    Telephony Provider setting says."""

    def _slot(self, call):
        return self._ensure_park_slot(7, call=call.id)

    def test_twilio_leg_with_no_provider_setting(self):
        self.env['ir.config_parameter'].sudo().set_param('connect.rest_provider', '')
        call = self._create_test_call(direction='incoming', status='in-progress')
        self.assertEqual(self._slot(call)._carrier_provider(), 'twilio')

    def test_twilio_tool_wins_over_provider_setting(self):
        call = self._create_test_call(direction='incoming', status='in-progress')
        call.tool_id = self.env['connect.tool'].create(
            {'name': 'Twilio line', 'adapter': 'twilio'})
        slot = self._slot(call)
        with patch.object(type(self.env['connect.settings']), 'get_param',
                          return_value='voicetel'):
            self.assertEqual(slot._carrier_provider(), 'twilio')
