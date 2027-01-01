# -*- coding: utf-8 -*-
"""The voice agent seam on VoiceTel: media targets, inbound admission and origination.

No voice agent module is installed here, so a stand-in answers for voice.conversation,
and the VoiceML client is a mock: no request leaves the test.
"""
from unittest.mock import MagicMock, patch
from xml.etree.ElementTree import fromstring

from odoo.exceptions import UserError
from odoo.addons.connect.tools import carrier as neutral
from odoo.tests import TransactionCase, new_test_user, tagged

from ..models.media import (
    EMERGENCY, HIGH_COST, KEY_BOUND, NO_CALLER_ID, NO_TARGET, NOT_PLACED, OUTBOUND_CONFIRMATION, OUTBOUND_OFF,
    OUTSIDE_SCOPE, PREMIUM, UNKNOWN_OUTCOME, USER_CAP)
from ..models.voiceml_response import Connect, VoiceResponse

OWN = '+15550000001'
CALLER = '+13125550111'
TO = '+13125550222'
STREAM = {'kind': 'stream', 'url': 'wss://crib.example.com/voice/realtime/twilio/tok-123'}
SIP = {'kind': 'sip', 'uri': 'sip:agent@pbx.example.com'}
KEY = 'k' * 43


class _Media(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env['connect.settings'].set_param('voicetel_auto_sync', False)
        self.user = new_test_user(self.env, login='voicetel_agent_caller', groups='base.group_user,connect.group_user')
        self.Media = self.env['connect.voicetel.media'].with_user(self.user)
        self.number = self.env['connect.voicetel.number'].create({'phone_number': OWN, 'destination': 'agent'})
        self.client = MagicMock()
        self.client.calls.create.return_value.sid = 'CAagent'
        for active in (
                patch.object(type(self.Media), '_transaction', lambda model, operation: operation(model.env)),
                patch.object(type(self.env['connect.settings']), 'get_voicetel_client', return_value=self.client)):
            active.start()
            self.addCleanup(active.stop)

    def confirm_outbound(self):
        self.env['ir.config_parameter'].sudo().set_param(OUTBOUND_CONFIRMATION, 'True')

    def stand_in(self, media=STREAM):
        """Register a voice.conversation that records each admission and answers with MEDIA."""
        admissions = []

        class Conversations:
            def __init__(self, env, ids=(), prefetch=()):
                self.env = env

            def sudo(self, flag=True):
                return self

            def _admit_inbound(self, provider, called_e164, caller_e164, call_ref):
                admissions.append((provider, called_e164, caller_e164, call_ref))
                return media

        active = patch.dict(self.env.registry.models, {'voice.conversation': Conversations})
        active.start()
        self.addCleanup(active.stop)
        return admissions

    def without_agent(self):
        absent = patch.dict(self.env.registry.models)
        absent.start()
        self.addCleanup(absent.stop)
        self.env.registry.models.pop('voice.conversation', None)


@tagged('post_install', '-at_install')
class TestMediaResponse(_Media):

    def test_a_stream_is_connected_then_hung_up(self):
        root = fromstring(str(self.Media._media_response(STREAM)))
        self.assertEqual([child.tag for child in root], ['Connect', 'Hangup'])
        self.assertEqual([(child.tag, child.attrib) for child in root.find('Connect')],
                         [('Stream', {'url': STREAM['url']})])

    def test_a_sip_target_is_one_dial_then_hung_up(self):
        root = fromstring(str(self.Media._media_response(SIP)))
        self.assertEqual([child.tag for child in root], ['Dial', 'Hangup'])
        self.assertEqual([(child.tag, child.text) for child in root.find('Dial')], [('Sip', SIP['uri'])])

    def test_what_voicetel_cannot_carry_has_no_response(self):
        for media in (None, {}, {'kind': 'stream'}, {'kind': 'sip', 'uri': 'sip:a@b.example.com?X-Tenant=acme'},
                      {'kind': 'stream', 'url': 'ws://crib.example.com/x'},
                      {'kind': 'stream', 'url': 'https://crib.example.com/x'},
                      {'kind': 'stream', 'url': 'wss://user:pw@crib.example.com/x'},
                      {'kind': 'stream', 'url': 'wss://crib.example.com/x\n<Hangup/>'},
                      {'kind': 'sip', 'uri': 'sip:a@b.example.com</Sip><Hangup/>'}, {'kind': 'tel', 'uri': OWN}):
            with self.subTest(media=media):
                self.assertIsNone(self.Media._media_response(media))

    def test_the_builder_nests_a_stream_with_its_parameters(self):
        response = VoiceResponse()
        stream = response.append(Connect()).stream('wss://crib.example.com/x', track='both_tracks')
        stream.parameter('session', 'abc')
        self.assertEqual(
            str(response),
            '<?xml version="1.0" encoding="UTF-8"?><Response><Connect><Stream url="wss://crib.example.com/x" '
            'track="both_tracks"><Parameter name="session" value="abc" /></Stream></Connect></Response>')


@tagged('post_install', '-at_install')
class TestInbound(_Media):

    def request(self, **extra):
        return dict({'Called': OWN, 'CallSid': 'CAin1', 'From': CALLER}, **extra)

    def test_an_agent_number_admits_the_call_once_and_renders_its_media(self):
        admissions = self.stand_in()
        xml = self.number.render(self.request())
        self.assertEqual(admissions, [('voicetel', OWN, CALLER, 'CAin1')])
        self.assertIn('<Connect><Stream url="%s"' % STREAM['url'], xml)
        self.assertIn('<Hangup', xml)

    def test_a_caller_that_is_not_a_number_is_admitted_as_nobody(self):
        admissions = self.stand_in()
        self.number.render(self.request(From='sip:anonymous@invalid'))
        self.assertEqual(admissions[0][2], '')

    def test_a_call_the_agent_does_not_take_is_told_so_and_hung_up(self):
        self.stand_in(media=None)
        xml = self.number.render(self.request())
        self.assertIn('<Say>', xml)
        self.assertIn('<Hangup', xml)
        self.assertNotIn('<Connect', xml)

    def test_a_call_with_no_sid_is_never_admitted(self):
        admissions = self.stand_in()
        xml = self.number.render(self.request(CallSid=''))
        self.assertFalse(admissions)
        self.assertNotIn('<Connect', xml)

    def test_without_the_voice_agent_module_the_number_is_not_configured(self):
        self.without_agent()
        self.assertNotIn('voice.conversation', self.env)
        self.assertIn('Number not configured', self.number.render(self.request()))

    def test_a_number_answered_by_voiceml_is_unchanged_while_the_agent_is_installed(self):
        admissions = self.stand_in()
        self.env['connect.settings'].set_param('api_url', 'https://pbx.example.com')
        app = self.env['connect.voicetel.voiceml'].create({'name': 'Hello'})
        self.number.write({'destination': 'voiceml', 'voiceml': app.id})
        xml = self.number.render(self.request())
        self.assertIn('<Say>Hello</Say>', xml)
        self.assertFalse(admissions)

    def test_the_route_reaches_the_agent_through_the_number(self):
        admissions = self.stand_in()
        with patch.object(type(self.env['connect.call']), 'on_voicetel_call_status', return_value=False):
            xml = self.env['connect.voicetel.number'].route_call(self.request())
        self.assertEqual(len(admissions), 1)
        self.assertIn('<Stream', xml)

    def test_choosing_the_agent_clears_the_application_the_number_had(self):
        app = self.env['connect.voicetel.voiceml'].create({'name': 'Hello'})
        self.number.write({'destination': 'voiceml', 'voiceml': app.id})
        self.assertEqual(self.number.voiceml, app)
        self.number.write({'destination': 'agent'})
        self.assertFalse(self.number.voiceml)


@tagged('post_install', '-at_install')
class TestOriginate(_Media):

    def originate(self, media=STREAM, caller=OWN, key=KEY):
        return self.Media._voice_originate(TO, caller, media, key)

    def test_outbound_that_is_not_confirmed_places_nothing(self):
        with self.assertRaises(UserError) as refused:
            self.originate()
        self.assertEqual(refused.exception.args[0], OUTBOUND_OFF)
        self.client.calls.create.assert_not_called()

    def test_a_confirmation_that_is_off_places_nothing(self):
        self.env['ir.config_parameter'].sudo().set_param(OUTBOUND_CONFIRMATION, 'False')
        with self.assertRaisesRegex(UserError, OUTBOUND_OFF):
            self.originate()
        self.client.calls.create.assert_not_called()

    def test_a_confirmed_call_rings_the_number_from_an_owned_caller_id_with_the_media(self):
        self.confirm_outbound()
        self.assertEqual(self.originate(), 'CAagent')
        (request,), _kwargs = self.client.calls.create.call_args
        self.assertEqual((request.to, request.from_), (TO, OWN))
        self.assertIn('<Connect><Stream url="%s"' % STREAM['url'], request.twiml)

    def test_the_call_reports_its_status_and_opens_a_ledger_row(self):
        self.confirm_outbound()
        self.originate()
        (request,), _kwargs = self.client.calls.create.call_args
        self.assertTrue(request.status_callback.endswith('voicetel/webhook/callstatus'))
        self.assertEqual(request.status_callback_event, ['initiated', 'answered', 'completed'])
        channel = self.env['connect.channel'].search([('sid', '=', 'CAagent')])
        self.assertEqual((channel.technical_direction, channel.called, channel.caller, channel.caller_user),
                         ('outbound-api', TO, OWN, self.user))

    def test_a_sip_target_is_dialed_in_the_twiml(self):
        self.confirm_outbound()
        self.originate(media=SIP)
        (request,), _kwargs = self.client.calls.create.call_args
        dial = fromstring(request.twiml).find('Dial')
        self.assertEqual([(child.tag, child.text) for child in dial], [('Sip', SIP['uri'])])
        self.assertEqual(dial.get('timeLimit'), str(self.env['connect.settings'].sudo().get_param('call_duration_limit')))

    def test_one_request_key_places_one_call(self):
        self.confirm_outbound()
        first = self.originate()
        second = self.originate()
        self.assertEqual((first, second), ('CAagent', 'CAagent'))
        self.assertEqual(self.client.calls.create.call_count, 1)

    def test_another_key_places_another_call(self):
        self.confirm_outbound()
        self.originate()
        self.client.calls.create.return_value.sid = 'CAsecond'
        self.assertEqual(self.originate(key='j' * 43), 'CAsecond')
        self.assertEqual(self.client.calls.create.call_count, 2)

    def test_a_caller_id_the_account_does_not_own_places_nothing(self):
        self.confirm_outbound()
        with self.assertRaisesRegex(UserError, NO_CALLER_ID):
            self.originate(caller='+15559999999')
        with self.assertRaisesRegex(UserError, NO_CALLER_ID):
            self.originate(caller=None)
        self.client.calls.create.assert_not_called()

    def test_a_target_voicetel_cannot_carry_places_nothing(self):
        self.confirm_outbound()
        with self.assertRaisesRegex(UserError, NO_TARGET):
            self.originate(media={'kind': 'stream', 'url': 'ws://crib.example.com/x'})
        self.client.calls.create.assert_not_called()

    def test_a_number_that_is_not_e164_places_nothing(self):
        self.confirm_outbound()
        with self.assertRaises(UserError):
            self.Media._voice_originate('5550000002', OWN, STREAM, KEY)
        self.client.calls.create.assert_not_called()

    def test_a_request_that_failed_is_not_retried_and_never_shows_the_token(self):
        self.confirm_outbound()
        self.client.calls.create.side_effect = RuntimeError(STREAM['url'])
        # assertRaises rolls back to a savepoint, which would undo the claim the committed cursor keeps.
        try:
            self.originate()
        except UserError as failed:
            self.assertEqual(failed.args[0], NOT_PLACED)
            self.assertNotIn('tok-123', str(failed))
        else:
            self.fail('The failed request raised nothing.')
        with self.assertRaisesRegex(UserError, UNKNOWN_OUTCOME):
            self.originate()
        self.assertEqual(self.client.calls.create.call_count, 1)

    def test_a_key_belongs_to_the_user_who_claimed_it(self):
        self.confirm_outbound()
        self.originate()
        self.client.calls.create.return_value.sid = 'CAother'
        other = new_test_user(self.env, login='voicetel_agent_other', groups='base.group_user,connect.group_user')
        self.assertEqual(self.Media.with_user(other)._voice_originate(TO, OWN, STREAM, KEY), 'CAother')
        self.assertEqual(self.client.calls.create.call_count, 2)

    def test_a_key_is_bound_to_its_number(self):
        self.confirm_outbound()
        self.originate()
        with self.assertRaisesRegex(UserError, KEY_BOUND):
            self.Media._voice_originate('+13125550199', OWN, STREAM, KEY)
        self.assertEqual(self.client.calls.create.call_count, 1)

    def test_numbers_the_policy_refuses_place_nothing(self):
        self.confirm_outbound()
        for number, words in (('+19005550100', PREMIUM), ('+13129760100', PREMIUM), ('+19115550100', EMERGENCY),
                              ('+13129115550', EMERGENCY), ('+12425550100', HIGH_COST), ('+442071838750', OUTSIDE_SCOPE)):
            with self.subTest(number=number):
                with self.assertRaisesRegex(UserError, words):
                    self.Media._voice_originate(number, OWN, STREAM, KEY)
        self.client.calls.create.assert_not_called()

    def test_the_hourly_cap_stops_a_new_key_but_not_a_repeat(self):
        self.confirm_outbound()
        with patch('odoo.addons.connect_voicetel.models.media.USER_CALLS_PER_HOUR', 1):
            self.originate()
            self.assertEqual(self.originate(), 'CAagent')
            with self.assertRaisesRegex(UserError, USER_CAP):
                self.originate(key='j' * 43)
        self.assertEqual(self.client.calls.create.call_count, 1)


@tagged('post_install', '-at_install')
class TestAgentDoor(_Media):
    """A menu choice that reaches a voice agent goes through the agent's own check."""

    def setUp(self):
        super().setUp()
        self.asked = []
        self.step = {'program': (neutral.Gather(event='agent_door:5', prompts=(neutral.Say('Your PIN?'),)),
                                 neutral.Redirect(event='flow:8'))}
        case = self

        class Conversations:
            def __init__(self, env, ids=(), prefetch=()):
                self.env = env

            def sudo(self, flag=True):
                return self

            def _agent_door(self, *args, **kwargs):
                case.asked.append((args, kwargs))
                return case.step

        class Agents(Conversations):
            _name = 'mnx.agent'

        active = patch.dict(self.env.registry.models, {'voice.conversation': Conversations, 'mnx.agent': Agents})
        active.start()
        self.addCleanup(active.stop)
        self.exten = self.env['connect.voicetel.exten'].create({'number': '9880'})
        ring = self.env['connect.voicetel.callflow'].create({'name': 'Ring a person'})
        human = self.env['connect.voicetel.exten'].create({'number': '9881', 'model': ring._name, 'res_id': ring.id})
        self.flow = self.env['connect.voicetel.callflow'].create({'name': 'Person or assistant', 'choices': [
            (0, 0, {'choice_digits': '1', 'exten': human.id}), (0, 0, {'choice_digits': '2', 'exten': self.exten.id})]})
        self.env['connect.settings'].set_param('api_url', 'https://pbx.example.com')

    def test_a_call_in_names_the_caller_and_the_choice_that_reaches_a_person(self):
        xml = self.exten._agent_door({'From': CALLER, 'To': OWN, 'CallSid': 'CA1', 'Direction': 'inbound'})
        args, kwargs = self.asked[0]
        self.assertEqual((args[0], *args[2:]), ('voicetel', CALLER, OWN, 'CA1', 'agent_door:%d' % self.exten.id))
        self.assertEqual(kwargs, {'answer': None, 'outbound': False,
                                  'person': {'event': 'flow:%d' % self.flow.id, 'key': '1'}})
        self.assertIn('voicetel/webhook/agent_door/5', xml)
        self.assertIn('voicetel/webhook/callflow/8/gather', xml)

    def test_a_call_out_names_the_number_we_dialled(self):
        self.exten._agent_door({'From': OWN, 'To': CALLER, 'CallSid': 'CA2', 'Direction': 'outbound-api'}, answer='12')
        args, kwargs = self.asked[0]
        self.assertEqual((args[2], args[3]), (CALLER, OWN))
        self.assertEqual((kwargs['answer'], kwargs['outbound']), ('12', True))

    def test_a_prompt_that_asks_for_consent_hands_over_its_wording(self):
        self.flow.write({'asks_ai_consent': True, 'prompt_message': 'This is our AI line. Press 2 to agree.'})
        self.exten._agent_door({'From': CALLER, 'To': OWN, 'CallSid': 'CA4'})
        self.assertEqual(self.asked[0][1]['consent'], 'This is our AI line. Press 2 to agree.')

    def test_a_phrase_said_at_the_menu_reaches_the_check(self):
        self.exten._agent_door({'From': CALLER, 'To': OWN, 'CallSid': 'CA6', 'SpokenPhrase': 'a silver lantern'})
        self.assertEqual(self.asked[0][1]['spoken'], 'a silver lantern')
        self.assertIsNone(self.asked[0][1]['answer'])

    def test_words_at_the_pin_question_reach_the_check(self):
        self.exten._agent_door({'From': CALLER, 'To': OWN, 'CallSid': 'CA7', 'SpeechResult': 'a silver lantern'}, answer='')
        self.assertEqual(self.asked[0][1]['spoken'], 'a silver lantern')

    def test_a_recorded_flow_records_the_agent_once_and_a_refusal_does_not_stop_the_call(self):
        self.flow.record_calls = True
        self.step = {'media': dict(STREAM)}
        call = self.env['connect.call'].sudo().create({})
        channel = self.env['connect.channel'].sudo().create({'sid': 'CA5', 'call': call.id})
        self.client.calls.start_recording.side_effect = RuntimeError('refused')
        with self.assertLogs('odoo.addons.connect_voicetel.models.channel', level='ERROR'):
            self.assertIn('Connect', self.exten._agent_door({'From': CALLER, 'To': OWN, 'CallSid': 'CA5'}, answer='1'))
        self.client.calls.start_recording.side_effect = None
        self.client.calls.start_recording.return_value.sid = 'RE5'
        self.client.calls.start_recording.reset_mock()
        for _webhook in range(2):
            self.exten._agent_door({'From': CALLER, 'To': OWN, 'CallSid': 'CA5'}, answer='1')
        self.client.calls.start_recording.assert_called_once()
        self.assertEqual(channel.recording_control_ref, 'RE5')

    def test_the_agent_is_connected_after_its_words(self):
        self.step = {'media': dict(STREAM, say='You are speaking with an AI assistant.')}
        root = fromstring(self.exten._agent_door({'From': CALLER, 'To': OWN, 'CallSid': 'CA3'}, answer=''))
        self.assertEqual([child.tag for child in root], ['Say', 'Connect', 'Hangup'])

    def test_a_voice_agent_is_a_destination_only_while_its_module_is_installed(self):
        self.assertIn('mnx.agent', dict(self.exten._dst_models()))
        self.without_agent()
        self.assertNotIn('mnx.agent', dict(self.exten._dst_models()))
