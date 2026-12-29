# -*- coding: utf-8 -*-
"""Call park over Twilio conferences, checked at the Twilio HTTP boundary."""

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from odoo import fields
from odoo.addons.connect.system_parameters import set_system_param
from odoo.addons.connect.tests.common import ConnectTestCase
from odoo.addons.connect_twilio.models.twilio_api import TwilioTransport
from odoo.addons.connect_twilio.tests.common import TwilioTestCommon, fixture_number, response
from odoo.tests import tagged
from odoo.tools import mute_logger

LOG = 'odoo.addons.connect_pbx.models.park_slot'


@tagged('post_install', '-at_install')
class TestParkTwilio(TwilioTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.account = 'AC' + uuid4().hex
        cls.settings = cls.env['connect.settings'].search([], limit=1)
        cls.settings.write({'account_sid': cls.account, 'auth_token': uuid4().hex})
        set_system_param(cls.env, 'connect.api_url', 'https://calls.example.org/')
        cls.settings.invalidate_model(['api_url'])
        cls.domain = ConnectTestCase._connect_domain.__func__(cls)
        cls.connect_user = cls._create_connect_user(
            'park_twilio_agent', username='parkagent%s' % uuid4().hex[:8], domain=cls.domain.id,
            client_enabled=True)
        cls.agent = cls.connect_user.user
        cls.agent.group_ids = [(4, cls.env.ref('connect.group_user').id)]

    def setUp(self):
        super().setUp()
        self.http = self.startPatcher(patch.object(TwilioTransport, 'request', side_effect=[]))
        self.settings.set_param('park_hold_music_audio_id', False)
        self.env['ir.config_parameter'].sudo().set_param('connect.default_hold_music_url', '')
        self.settings.set_param('park_announcement_enabled', False)
        self.settings.set_param('park_timeout', 0)
        callers = self.env['connect.twilio.outgoing_callerid']
        callers.search([('is_default', '=', True)]).write({'is_default': False})
        self.caller_id = fixture_number(61)
        self.callerid = callers.create({
            'friendly_name': 'Park', 'number': self.caller_id, 'is_default': True,
            'callerid_type': 'number', 'sid': 'PN' + uuid4().hex})
        self.call = self.env['connect.call'].create({
            'status': 'in-progress', 'direction': 'incoming', 'caller': fixture_number(62)})
        Channel = self.env['connect.channel']
        self.caller_leg = Channel.create({
            'call': self.call.id, 'sid': 'CA' + uuid4().hex, 'twilio_account_sid': self.account,
            'status': 'in-progress', 'technical_direction': 'inbound'})
        self.agent_leg = Channel.create({
            'call': self.call.id, 'sid': 'CA' + uuid4().hex, 'twilio_account_sid': self.account,
            'status': 'in-progress', 'parent_channel': self.caller_leg.id,
            'called_user': self.agent.id, 'technical_direction': 'outbound-dial'})

    def _slot(self, number):
        return self.env['connect.park_slot'].search([('name', '=', number)], limit=1)

    def _park(self, number):
        return self.env['connect.park_slot'].with_user(self.agent).park_call(
            {'provider': 'twilio', 'channel_sid': self.agent_leg.sid, 'slot': number})

    def _sent(self, path):
        """The data of the one request, checked against its method and path."""
        self.assertEqual(self.http.call_count, 1)
        method, url = self.http.call_args.args[:2]
        self.assertEqual(method, 'POST')
        parts = urlsplit(url)
        self.assertTrue(parts.netloc.startswith('api.') and parts.netloc.endswith('twilio.com'), url)
        self.assertEqual(parts.path, '/2010-04-01/Accounts/%s/%s' % (self.account, path))
        return self.http.call_args.kwargs['data']

    def _park_twiml(self, number):
        self.http.side_effect = [response({'sid': self.caller_leg.sid, 'account_sid': self.account})]
        self.assertEqual(self._park(number), {'success': True, 'slot': number})
        return self._sent('Calls/%s.json' % self.caller_leg.sid)['Twiml']

    def test_park_moves_only_the_other_leg_onto_the_hold_music(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.default_hold_music_url', 'https://hold.example/default.mp3')
        twiml = self._park_twiml(3)
        self.assertIn('endConferenceOnExit="false"', twiml)
        self.assertIn('>park-3</Conference>', twiml)
        self.assertIn('waitUrl="https://hold.example/default.mp3"', twiml)
        self.assertIn('waitMethod="GET"', twiml)

    def test_park_without_hold_music_leaves_twilio_its_own(self):
        twiml = self._park_twiml(3)
        self.assertNotIn('waitUrl', twiml)
        self.assertNotIn('waitMethod', twiml)

    def test_park_refused_by_twilio_frees_the_slot(self):
        self.http.side_effect = [response({'code': 20404, 'message': 'Not found', 'status': 404}, 404)]
        with mute_logger(LOG):
            result = self._park(4)
        self.assertFalse(result['success'])
        self.assertFalse(self._slot(4).call)

    def test_park_of_a_room_leg_points_at_the_conference_controls(self):
        room = self.env['connect.twilio.conference'].create({
            'call_id': self.call.id, 'root_id': self.caller_leg.id, 'account_sid': self.account,
            'caller_id': self.caller_id})
        self.caller_leg.sudo().twilio_room_id = room
        with patch(LOG + '.logger') as log:
            result = self._park(5)
        log.info.assert_called_once()
        log.exception.assert_not_called()
        self.assertFalse(result['success'])
        self.assertIn('Use the conference controls on the call card.', result['error'])
        self.assertFalse(self._slot(5).call)
        self.http.assert_not_called()

    def _occupy(self, number):
        slot = self._slot(number)
        slot.write({
            'call': self.call.id, 'caller_channel_sid': self.caller_leg.sid,
            'conference_name': 'park-%s' % number, 'parked_by': self.agent.id,
            'parked_at': fields.Datetime.now(), 'retrieve_leg_ref': False, 'rang_back': False})
        return slot

    def test_retrieve_rings_the_agents_browser_into_the_room(self):
        slot = self._occupy(3)
        sid = 'CA' + uuid4().hex
        self.http.side_effect = [response({'sid': sid}, 201)]
        result = self.env['connect.park_slot'].with_user(self.agent).unpark_call(3)
        self.assertEqual(result, {'success': True, 'slot': 3})
        data = self._sent('Calls.json')
        self.assertEqual(data['To'], 'client:%s' % self.connect_user.get_client_identity())
        self.assertEqual(data['From'], self.caller_id)
        self.assertIn('endConferenceOnExit="true"', data['Twiml'])
        self.assertIn('>park-3</Conference>', data['Twiml'])
        self.assertIn('/twilio/webhook/callstatus#e=', data['StatusCallback'])
        self.assertEqual(slot.retrieve_leg_ref, sid)

    def test_the_caller_hanging_up_cancels_the_ringing_agent_leg(self):
        slot = self._occupy(3)
        sid = 'CA' + uuid4().hex
        slot.write({'retrieve_leg_ref': sid, 'retrieving_user': self.agent.id})
        self.http.side_effect = [
            response({'code': 21220, 'message': 'Call is not in-progress', 'status': 400}, 400),
            response({'sid': sid, 'account_sid': self.account})]
        self.env['connect.park_slot']._on_leg_status(self.caller_leg.sid, 'completed')
        self.assertEqual(
            [call.kwargs['data']['Status'] for call in self.http.call_args_list],
            ['completed', 'canceled'])
        self.assertTrue(urlsplit(self.http.call_args.args[1]).path.endswith('/Calls/%s.json' % sid))
        self.assertFalse(slot.call)

    def test_the_caller_hanging_up_ends_an_agent_leg_that_just_answered(self):
        """The agent answered, and the caller left before that was reported."""
        slot = self._occupy(3)
        sid = 'CA' + uuid4().hex
        slot.write({'retrieve_leg_ref': sid, 'retrieving_user': self.agent.id})
        self.http.side_effect = [response({'sid': sid, 'account_sid': self.account})]
        self.env['connect.park_slot']._on_leg_status(self.caller_leg.sid, 'completed')
        self.assertEqual(self._sent('Calls/%s.json' % sid)['Status'], 'completed')
        self.assertFalse(slot.call)

    def test_retrieve_without_a_caller_id_sends_nothing(self):
        self._occupy(6)
        self.callerid.is_default = False
        with mute_logger(LOG):
            result = self.env['connect.park_slot'].with_user(self.agent).unpark_call(6)
        self.assertEqual(result, {'success': False, 'error': 'No caller ID available'})
        self.http.assert_not_called()

    def test_timeout_ring_back_says_why_before_joining_the_room(self):
        slot = self._occupy(1)
        slot.parked_at = fields.Datetime.now() - timedelta(seconds=600)
        self.settings.set_param('park_timeout', 300)
        self.http.side_effect = [response({'sid': 'CA' + uuid4().hex}, 201)]
        self.env['connect.park_slot'].check_park_timeouts()
        twiml = self._sent('Calls.json')['Twiml']
        self.assertIn('Parked call on slot 1 has timed out.</Say>', twiml)
        self.assertLess(twiml.index('<Say'), twiml.index('<Dial'))

    def test_forward_moves_the_caller_leg(self):
        app = self.domain.application
        self.assertTrue(app.voice_url)
        self.http.side_effect = [response({'sid': self.caller_leg.sid, 'account_sid': self.account})]
        result = self.env['connect.channel'].with_user(self.agent).forward_softphone_call(
            {'provider': 'twilio', 'channel_sid': self.agent_leg.sid, 'number': fixture_number(63)})
        self.assertEqual(result['channel_sid'], self.caller_leg.sid)
        self._sent('Calls/%s.json' % self.caller_leg.sid)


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
