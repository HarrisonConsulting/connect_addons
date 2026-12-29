# -*- coding: utf-8 -*-
"""Tests for connect.park_slot model (call parking)."""

from datetime import timedelta
from unittest.mock import patch, MagicMock
from uuid import uuid4

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger
from odoo.addons.connect.tests.common import ConnectTestCase


@tagged('post_install', '-at_install')
class TestParkSlotComputed(ConnectTestCase):
    """Test computed fields on park slots."""

    def test_is_occupied_with_call(self):
        """Slot linked to a call computes is_occupied = True."""
        call = self._create_test_call(direction='incoming', status='in-progress')
        slot = self._ensure_park_slot(1, call=call.id)
        self.assertTrue(slot.is_occupied)

    def test_is_occupied_without_call(self):
        """Slot with no call computes is_occupied = False."""
        slot = self._ensure_park_slot(2, call=False)
        self.assertFalse(slot.is_occupied)

    def test_caller_display_with_partner(self):
        """Caller display shows partner name when call has a partner."""
        call = self._create_test_call(
            direction='incoming', status='in-progress',
            partner=self.partner_1.id,
        )
        slot = self._ensure_park_slot(3, call=call.id)
        self.assertEqual(slot.caller_display, 'Test Partner')

    def test_caller_display_without_partner(self):
        """Caller display shows caller number when no partner."""
        call = self._create_test_call(
            direction='incoming', status='in-progress',
            caller='+15551234567',
        )
        slot = self._ensure_park_slot(4, call=call.id)
        self.assertEqual(slot.caller_display, '+15551234567')

    def test_caller_display_of_another_users_call(self):
        """A plain user sees who waits in a slot holding a call they cannot read."""
        reader = new_test_user(
            self.env, login='park-reader-%s' % uuid4().hex,
            groups='base.group_user,connect.group_user')
        call = self._create_test_call(
            direction='incoming', status='in-progress', caller='+15551230000')
        slot = self._ensure_park_slot(8, call=call.id)
        self.assertEqual(slot.with_user(reader).caller_display, '+15551230000')

    def test_caller_display_empty(self):
        """Caller display is empty string when no call linked."""
        slot = self._ensure_park_slot(5, call=False)
        self.assertEqual(slot.caller_display, '')

    def test_park_duration_when_occupied(self):
        """Park duration computes elapsed seconds for occupied slot."""
        call = self._create_test_call(direction='incoming', status='in-progress')
        slot = self._ensure_park_slot(
            6, call=call.id,
            parked_at=fields.Datetime.now() - timedelta(seconds=120))
        self.assertGreaterEqual(slot.park_duration, 119)

    def test_park_duration_when_empty(self):
        """Park duration is 0 for empty slot."""
        slot = self._ensure_park_slot(7, call=False)
        self.assertEqual(slot.park_duration, 0)


@tagged('post_install', '-at_install')
class TestParkSlotConstraints(ConnectTestCase):
    """Test slot number constraints."""

    def test_slot_number_below_range(self):
        """Slot number below 1 raises ValidationError."""
        with self.assertRaises(ValidationError):
            self.env['connect.park_slot'].create({'name': 0})

    def test_slot_number_above_range(self):
        """Slot number above configured max raises ValidationError."""
        with self.assertRaises(ValidationError):
            self.env['connect.park_slot'].create({'name': 100})


@tagged('post_install', '-at_install')
class TestSyncSlots(ConnectTestCase):
    """Test sync_slots method."""

    def test_sync_creates_missing_slots(self):
        """sync_slots creates slots up to configured count."""
        ParkSlot = self.env['connect.park_slot']
        # Clear any existing slots
        ParkSlot.search([]).unlink()

        with patch.object(
            self.env['connect.settings'].__class__, 'get_param',
            side_effect=lambda param, default=False: 5 if param == 'park_slot_count' else default,
        ):
            ParkSlot.sync_slots()

        slots = ParkSlot.search([])
        self.assertEqual(len(slots), 5)
        self.assertEqual(sorted(slots.mapped('name')), [1, 2, 3, 4, 5])

    def test_sync_removes_excess_empty_slots(self):
        """sync_slots removes empty slots beyond the configured count."""
        ParkSlot = self.env['connect.park_slot']
        ParkSlot.search([]).unlink()

        # Create 9 slots
        for i in range(1, 10):
            ParkSlot.create({'name': i})

        # Now sync to 5
        with patch.object(
            self.env['connect.settings'].__class__, 'get_param',
            side_effect=lambda param, default=False: 5 if param == 'park_slot_count' else default,
        ):
            ParkSlot.sync_slots()

        slots = ParkSlot.search([])
        self.assertEqual(len(slots), 5)

    def test_sync_preserves_occupied_excess_slots(self):
        """sync_slots does not remove occupied slots even if beyond count."""
        ParkSlot = self.env['connect.park_slot']
        ParkSlot.search([]).unlink()

        # Create slots 1-9
        for i in range(1, 10):
            ParkSlot.create({'name': i})

        # Occupy slot 8
        call = self._create_test_call(direction='incoming', status='in-progress')
        slot8 = ParkSlot.search([('name', '=', 8)])
        slot8.write({'call': call.id})

        # Sync to 5 - slot 8 should remain because it's occupied
        with patch.object(
            self.env['connect.settings'].__class__, 'get_param',
            side_effect=lambda param, default=False: 5 if param == 'park_slot_count' else default,
        ):
            ParkSlot.sync_slots()

        remaining = ParkSlot.search([])
        remaining_numbers = set(remaining.mapped('name'))
        # Slots 1-5 + slot 8 (occupied)
        self.assertIn(8, remaining_numbers)
        self.assertTrue(all(n in remaining_numbers for n in range(1, 6)))


class ParkCase(ConnectTestCase):
    """A fake carrier that parks, two plain Connect users and a real inbound call."""

    def setUp(self):
        super().setUp()
        Carrier = type(self.env['connect.carrier'])
        self.park = MagicMock()
        self.retrieve = MagicMock(return_value='LEG-retrieve')
        self.leg_state = MagicMock(return_value=None)
        self.end_leg = MagicMock()
        self.carrier_patchers = {}
        for name, double in (('_carrier_park_call_fake', self.park),
                             ('_carrier_retrieve_call_fake', self.retrieve),
                             ('_carrier_leg_state_fake', self.leg_state),
                             ('_carrier_end_leg_fake', self.end_leg)):
            patcher = patch.object(Carrier, name, double, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
            self.carrier_patchers[name] = patcher
        self.agent = self._connect_user('park-agent')
        self.other = self._connect_user('park-other')
        self.call = self.env['connect.call'].create(
            {'status': 'in-progress', 'direction': 'incoming', 'caller': '+15551230001'})
        Channel = self.env['connect.channel']
        self.caller_leg = Channel.create({
            'call': self.call.id, 'sid': 'CA' + uuid4().hex, 'status': 'in-progress',
            'technical_direction': 'inbound'})
        self.agent_leg = Channel.create({
            'call': self.call.id, 'sid': 'CA' + uuid4().hex, 'status': 'in-progress',
            'parent_channel': self.caller_leg.id, 'called_user': self.agent.id,
            'technical_direction': 'outbound-dial'})
        self.Slot = self.env['connect.park_slot']
        self.settings = self.env['connect.settings'].sudo()
        self.settings.set_param('park_timeout', 0)

    def _connect_user(self, login):
        user = new_test_user(
            self.env, login='%s-%s' % (login, uuid4().hex),
            groups='base.group_user,connect.group_user')
        ConnectUser = self.env['connect.user']
        values = {name: False for name in ('sip_enabled', 'client_enabled', 'voicetel_sip_enabled')
                  if name in ConnectUser._fields}
        ConnectUser.with_context(
            no_clear_cache=True, no_twilio_create=True, no_voicetel_create=True,
        ).create(dict(values, user=user.id))
        return user

    def _payload(self, slot, leg=None, provider='fake'):
        return {'provider': provider, 'channel_sid': (leg or self.agent_leg).sid, 'slot': slot}

    def _park(self, slot, user=None, **kwargs):
        return self.Slot.with_user(user or self.agent).park_call(self._payload(slot, **kwargs))

    def _slot(self, number):
        return self.Slot.search([('name', '=', number)], limit=1)

    def _occupy(self, number, **values):
        return self._ensure_park_slot(number, **dict({
            'call': self.call.id, 'caller_channel_sid': self.caller_leg.sid,
            'conference_name': 'park-%s' % number, 'parked_by': self.agent.id,
            'parked_at': fields.Datetime.now(), 'retrieve_leg_ref': False,
            'retrieving_user': False, 'rang_back': False}, **values))


@tagged('post_install', '-at_install')
class TestParkCall(ParkCase):

    def test_the_leg_owner_parks_the_other_party(self):
        self.settings.set_param('park_timeout', 120)
        result = self._park(2)
        self.assertEqual(result, {'success': True, 'slot': 2})
        slot = self._slot(2)
        self.assertEqual(slot.call, self.call)
        self.assertEqual(slot.caller_channel_sid, self.caller_leg.sid)
        self.assertEqual(slot.parked_by, self.agent)
        self.park.assert_called_once()
        self.assertEqual(self.park.call_args.args, (slot, self.caller_leg.sid))
        cron = self.env.ref('connect_pbx.ir_cron_park_timeout')
        self.assertTrue(self.env['ir.cron.trigger'].sudo().search([
            ('cron_id', '=', cron.id),
            ('call_at', '=', slot.parked_at + timedelta(seconds=120))]))

    def test_a_rollback_after_the_move_names_the_room(self):
        self.env.cr.postrollback.clear()
        self.assertTrue(self._park(2)['success'])
        with self.assertLogs('odoo.addons.connect_pbx.models.park_slot', level='ERROR') as logs:
            self.env.cr.postrollback.run()
        self.assertIn('room park-2', logs.output[0])
        self.assertIn(self.caller_leg.sid, logs.output[0])

    def test_an_occupied_slot_is_refused(self):
        self._occupy(3)
        result = self._park(3)
        self.assertFalse(result['success'])
        self.assertIn('Slot 3 is occupied', result['error'])
        self.park.assert_not_called()

    def test_a_missing_slot_number_is_refused(self):
        result = self._park(99)
        self.assertFalse(result['success'])
        self.assertIn('no slot 99', result['error'])
        self.park.assert_not_called()

    def test_another_users_leg_is_refused(self):
        result = self._park(2, user=self.other)
        self.assertFalse(result['success'])
        self.assertFalse(self._slot(2).call)
        self.park.assert_not_called()

    def test_a_carrier_without_park_claims_no_slot(self):
        result = self._park(2, provider='none')
        self.assertFalse(result['success'])
        self.assertIn('does not offer park call', result['error'])
        self.assertFalse(self._slot(2).call)

    def test_a_carrier_failure_frees_the_slot(self):
        self.park.side_effect = Exception('carrier down')
        with mute_logger('odoo.addons.connect_pbx.models.park_slot'):
            result = self._park(2)
        self.assertFalse(result['success'])
        self.assertIn('carrier down', result['error'])
        self.assertFalse(self._slot(2).call)

    def test_an_ended_leg_is_refused(self):
        self.agent_leg.status = 'completed'
        result = self._park(2)
        self.assertFalse(result['success'])
        self.assertIn('only during an active call', result['error'])


@tagged('post_install', '-at_install')
class TestUnparkCall(ParkCase):

    def setUp(self):
        super().setUp()
        patcher = patch.object(type(self.Slot), '_carrier_provider', return_value='fake')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.slot = self._occupy(4)

    def _unpark(self, user=None):
        return self.Slot.with_user(user or self.other).unpark_call(4)

    def test_retrieve_keeps_the_slot_while_ringing(self):
        self.assertEqual(self._unpark(), {'success': True, 'slot': 4})
        self.assertEqual(self.slot.call, self.call)
        self.assertEqual(self.slot.retrieve_leg_ref, 'LEG-retrieve')
        self.assertEqual(self.slot.retrieving_user, self.other)

    def test_an_answered_retrieve_clears_the_slot(self):
        self._unpark()
        self.Slot._on_leg_status('LEG-retrieve', 'in-progress')
        self.assertFalse(self.slot.call)
        self.assertFalse(self.slot.retrieve_leg_ref)

    def test_an_unanswered_retrieve_leaves_the_caller_parked(self):
        self._unpark()
        self.Slot._on_leg_status('LEG-retrieve', 'no-answer')
        self.assertEqual(self.slot.call, self.call)
        self.assertFalse(self.slot.retrieve_leg_ref)
        self.assertFalse(self.slot.retrieving_user)

    def test_a_ringing_slot_is_refused_until_the_leg_has_ended(self):
        self._unpark()
        result = self._unpark(self.agent)
        self.assertFalse(result['success'])
        self.assertIn('is ringing %s' % self.other.name, result['error'])
        self.leg_state.return_value = 'no-answer'
        self.assertTrue(self._unpark(self.agent)['success'])
        self.assertEqual(self.slot.retrieving_user, self.agent)

    def test_a_user_without_a_connect_user_is_refused(self):
        stranger = new_test_user(
            self.env, login='park-stranger-%s' % uuid4().hex,
            groups='base.group_user,connect.group_user')
        result = self._unpark(stranger)
        self.assertEqual(result, {'success': False, 'error': 'User not configured for telephony'})
        self.retrieve.assert_not_called()

    def test_the_parked_caller_hanging_up_frees_the_slot(self):
        self.env['connect.channel'].process_channel_event(
            {'sid': self.caller_leg.sid, 'status': 'completed'})
        self.assertFalse(self.slot.call)
        self.end_leg.assert_not_called()

    def test_the_caller_hanging_up_ends_the_ringing_leg(self):
        self._unpark()
        self.Slot._on_leg_status(self.caller_leg.sid, 'completed')
        self.end_leg.assert_called_once_with('LEG-retrieve')
        self.assertFalse(self.slot.call)

    def test_a_refused_hang_up_still_frees_the_slot(self):
        self._unpark()
        self.end_leg.side_effect = Exception('carrier down')
        with self.assertLogs('odoo.addons.connect_pbx.models.park_slot', level='WARNING'):
            self.Slot._on_leg_status(self.caller_leg.sid, 'completed')
        self.assertFalse(self.slot.call)


@tagged('post_install', '-at_install')
class TestCheckParkTimeouts(ParkCase):

    def setUp(self):
        super().setUp()
        patcher = patch.object(type(self.Slot), '_carrier_provider', return_value='fake')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.startPatcher(patch.object(
            type(self.env['ir.cron']), '_commit_progress', autospec=True, return_value=60.0))
        self.settings.set_param('park_timeout', 300)
        for slot in self.Slot.search([('call', '!=', False)]):
            slot._clear_slot()

    def _timed(self, seconds, **values):
        return self._occupy(5, parked_at=fields.Datetime.now() - timedelta(seconds=seconds), **values)

    def test_a_timed_out_call_rings_the_parker_back_once(self):
        slot = self._timed(400)
        self.Slot.check_park_timeouts()
        self.assertTrue(slot.rang_back)
        self.assertEqual(slot.retrieve_leg_ref, 'LEG-retrieve')
        self.assertEqual(slot.retrieving_user, self.agent)
        self.assertEqual(slot.call, self.call)
        self.Slot._on_leg_status('LEG-retrieve', 'no-answer')
        self.Slot.check_park_timeouts()
        self.retrieve.assert_called_once()

    def test_a_parker_without_telephony_keeps_the_caller_parked(self):
        stranger = new_test_user(self.env, login='park-gone-%s' % uuid4().hex)
        slot = self._timed(400, parked_by=stranger.id)
        with mute_logger('odoo.addons.connect_pbx.models.park_slot'):
            self.Slot.check_park_timeouts()
        self.assertTrue(slot.rang_back)
        self.assertEqual(slot.call, self.call)
        self.retrieve.assert_not_called()

    def test_a_slot_another_request_holds_is_not_rung(self):
        slot = self._timed(400)
        with patch.object(type(self.Slot), 'try_lock_for_update',
                          return_value=self.Slot.browse()):
            self.Slot.check_park_timeouts()
        self.retrieve.assert_not_called()
        self.assertFalse(slot.rang_back)

    def test_a_slot_retrieved_before_the_lock_is_not_rung(self):
        slot = self._timed(400)

        def lock(slots, **kwargs):
            slots.write({'retrieve_leg_ref': 'LEG-other', 'retrieving_user': self.other.id})
            return slots

        with patch.object(type(self.Slot), 'try_lock_for_update', autospec=True, side_effect=lock):
            self.Slot.check_park_timeouts()
        self.retrieve.assert_not_called()
        self.assertEqual(slot.retrieve_leg_ref, 'LEG-other')

    def test_a_recent_park_is_left_alone(self):
        slot = self._timed(60)
        self.Slot.check_park_timeouts()
        self.assertFalse(slot.rang_back)
        self.retrieve.assert_not_called()


@tagged('post_install', '-at_install')
class TestParkAccess(ParkCase):

    def test_a_plain_user_lists_another_users_parked_call(self):
        self._occupy(6)
        rows = self.Slot.with_user(self.other).get_park_slots()
        row = next(row for row in rows if row['slot'] == 6)
        self.assertTrue(row['occupied'])
        self.assertEqual(row['caller'], '+15551230001')
        self.assertEqual(row['parked_by'], self.agent.name)
        self.assertFalse(row['ringing'])
        self.assertFalse(row['timed_out'])
        self._slot(6).rang_back = True
        rows = self.Slot.with_user(self.other).get_park_slots()
        self.assertTrue(next(row for row in rows if row['slot'] == 6)['timed_out'])

    def test_a_plain_user_cannot_edit_or_delete_a_slot(self):
        slot = self._occupy(6).with_user(self.agent)
        with self.assertRaises(AccessError):
            slot.write({'caller_channel_sid': 'CAother'})
        with self.assertRaises(AccessError):
            slot.unlink()

    def test_retrieving_an_empty_slot_from_the_list_raises(self):
        with self.assertRaises(UserError):
            self._ensure_park_slot(9, call=False).action_unpark()


@tagged('post_install', '-at_install')
class TestParkCapability(ParkCase):

    def test_park_needs_both_carrier_actions(self):
        Channel = self.env['connect.channel']
        self.assertTrue(Channel.softphone_capabilities('fake')['park'])
        self.carrier_patchers['_carrier_retrieve_call_fake'].stop()
        self.assertFalse(Channel.softphone_capabilities('fake')['park'])
        self.assertFalse(Channel.softphone_capabilities(False)['park'])


@tagged('post_install', '-at_install')
class TestParkHoldMusic(ConnectTestCase):
    """A parked caller hears the Park Hold Music, else the Default Hold Music
    URL a holding queue caller also falls back to, else the carrier's own."""

    PARKED = 'https://hold.example/park.mp3'
    DEFAULT = 'https://hold.example/default.mp3'

    def setUp(self):
        super().setUp()
        self.slot = self._ensure_park_slot(1)
        self.settings = self.env['connect.settings'].sudo()
        self.audio = self.env['connect.audio'].create({
            'name': 'Park hold loop',
            'source': 'external_url',
            'static_url': self.PARKED,
        })
        self.audio.action_mark_reviewed()

    def _configure(self, park_audio, default_url):
        self.settings.set_param('park_hold_music_audio_id', park_audio.id if park_audio else False)
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.default_hold_music_url', default_url)

    def test_the_park_hold_music_plays_first(self):
        self._configure(self.audio, self.DEFAULT)
        with patch.object(type(self.audio), 'get_play_url', return_value=self.PARKED):
            self.assertEqual(self.slot._hold_music_url(), self.PARKED)

    def test_a_spoken_park_audio_falls_back_to_the_default(self):
        self._configure(self.audio, self.DEFAULT)
        with patch.object(type(self.audio), 'get_play_url', return_value=None):
            self.assertEqual(self.slot._hold_music_url(), self.DEFAULT)

    def test_a_park_audio_that_fails_to_render_falls_back_to_the_default(self):
        self._configure(self.audio, self.DEFAULT)
        with patch.object(type(self.audio), 'get_play_url',
                          side_effect=ValidationError('No API URL')), \
                self.assertLogs('odoo.addons.connect_pbx.models.park_slot', level='ERROR'):
            self.assertEqual(self.slot._hold_music_url(), self.DEFAULT)

    def test_without_park_hold_music_the_default_plays(self):
        self._configure(None, self.DEFAULT)
        self.assertEqual(self.slot._hold_music_url(), self.DEFAULT)

    def test_with_neither_the_carrier_plays_its_own(self):
        self._configure(None, '')
        self.assertIsNone(self.slot._hold_music_url())
