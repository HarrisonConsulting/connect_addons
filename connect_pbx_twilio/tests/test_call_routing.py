# -*- coding: utf-8 -*-
"""Where a Twilio call goes: numbers, call flows, their hours and their choices."""

from unittest.mock import patch

from freezegun import freeze_time

from odoo.tests import tagged

from odoo.addons.connect_twilio.tests.common import TwilioTestCommon

HELLO = '<Response><Say>Hello</Say></Response>'


class RoutingCase(TwilioTestCommon):

    def _audio(self, text):
        return self.env['connect.audio'].create({
            'name': text, 'source': 'twilio_tts', 'static_text': text, 'state': 'reviewed'})

    def _callflow(self, **values):
        return self.env['connect.twilio.callflow'].create({'name': 'Main IVR', **values})

    def _renders(self, record):
        return patch.object(type(record), 'render', return_value=HELLO)


@tagged('post_install', '-at_install')
class TestCallflowHours(RoutingCase):

    def _open_at(self, moment, start, end, timezone='UTC', enabled=True):
        callflow = self._callflow(
            business_hours_enabled=enabled, business_hours_start=start, business_hours_end=end,
            business_hours_timezone=timezone)
        with freeze_time('2026-01-14 %s:00' % moment):
            return callflow._is_business_hours()

    def test_a_flow_without_hours_is_always_open(self):
        self.assertTrue(self._open_at('03:00', 9, 17, enabled=False))

    def test_the_start_is_open_and_the_end_is_closed(self):
        for moment, is_open in (('08:59', False), ('09:00', True), ('16:59', True), ('17:00', False)):
            self.assertEqual(self._open_at(moment, 9, 17), is_open, moment)

    def test_hours_may_run_past_midnight(self):
        for moment, is_open in (('21:59', False), ('22:00', True), ('02:00', True), ('06:00', False), ('12:00', False)):
            self.assertEqual(self._open_at(moment, 22, 6), is_open, moment)

    def test_the_hours_are_read_in_their_time_zone(self):
        for moment, is_open in (('13:59', False), ('14:00', True)):
            self.assertEqual(self._open_at(moment, 9, 17, timezone='US/Eastern'), is_open, moment)

    def test_a_closed_flow_plays_its_message_and_takes_a_voicemail(self):
        closed = self._audio('We are closed for the day.')
        spoken = str(self._callflow(after_hours_audio_id=closed.id, after_hours_voicemail=True)._render_after_hours())
        self.assertIn('We are closed for the day.', spoken)
        self.assertIn('<Record', spoken)
        self.assertIn('<Record', str(self._callflow(after_hours_voicemail=True)._render_after_hours()))

    def test_a_closed_flow_without_voicemail_hangs_up(self):
        closed = self._audio('Office is closed.')
        spoken = str(self._callflow(after_hours_audio_id=closed.id, after_hours_voicemail=False)._render_after_hours())
        self.assertIn('Office is closed.', spoken)
        self.assertIn('<Hangup', spoken)
        self.assertNotIn('<Record', spoken)


@tagged('post_install', '-at_install')
class TestCallflowOutcome(RoutingCase):

    def _after_the_ring(self, status, **values):
        callflow = self._callflow(voicemail_audio_id=self._audio('Please leave your message.').id, **values)
        return str(callflow.on_call_action(callflow.id, {'DialCallStatus': status}))

    def test_an_answered_call_hangs_up(self):
        spoken = self._after_the_ring('completed', voicemail_enabled=True)
        self.assertIn('<Hangup', spoken)
        self.assertNotIn('<Record', spoken)

    def test_an_unanswered_call_reaches_the_voicemail(self):
        spoken = self._after_the_ring('no-answer', voicemail_enabled=True)
        self.assertIn('Please leave your message.', spoken)
        self.assertIn('<Record', spoken)

    def test_without_voicemail_an_unanswered_call_hangs_up(self):
        spoken = self._after_the_ring('busy', voicemail_enabled=False)
        self.assertIn('<Hangup', spoken)
        self.assertNotIn('<Record', spoken)


@tagged('post_install', '-at_install')
class TestCallflowChoices(RoutingCase):

    def setUp(self):
        super().setUp()
        self.callflow = self._callflow(gather_input=True, gather_input_type='dtmf speech')
        self.exten = self.env['connect.twilio.exten'].create({
            'number': '9910', 'model': 'connect.twilio.callflow', 'res_id': self.callflow.id})
        self.choice = self.env['connect.twilio.callflow_choice'].create({
            'callflow': self.callflow.id, 'choice_digits': '1', 'exten': self.exten.id, 'speech': 'sales'})

    def test_a_key_or_a_word_reaches_the_extension(self):
        for request in ({'Digits': '1', 'SpeechResult': ''}, {'Digits': '', 'SpeechResult': 'I need sales help'}):
            with self._renders(self.exten) as render:
                self.assertEqual(self.callflow.gather_action(self.callflow.id, request), HELLO)
            render.assert_called_once()

    def test_another_key_asks_again(self):
        with self._renders(self.callflow) as render:
            self.callflow.gather_action(self.callflow.id, {'Digits': '9', 'SpeechResult': ''})
        self.assertTrue(render.call_args.kwargs['params']['invalid_input'])

    def test_the_choices_go_with_the_flow(self):
        self.callflow.unlink()
        self.assertFalse(self.choice.exists())


@tagged('post_install', '-at_install')
class TestNumberRouting(RoutingCase):

    CALLED = '+15550001234'

    def _number(self, **values):
        return self.env['connect.twilio.number'].with_context(skip_twilio_sync=True).create({
            'phone_number': self.CALLED, **values})

    def _call(self, called):
        with patch.object(type(self.env['connect.call']), 'on_call_status'):
            return str(self.env['connect.twilio.number'].route_call({
                'Called': called, 'Caller': '+15551234567', 'CallSid': 'CA_route',
                'CallStatus': 'ringing', 'Direction': 'inbound'}))

    def test_a_call_reaches_what_its_number_names(self):
        callflow = self._callflow()
        twiml = self.env['connect.twilio.twiml'].with_context(install_mode=True).create({'name': 'Test TwiML'})
        number = self._number()
        for destination, record in (('callflow', callflow), ('twiml', twiml)):
            number.write({'destination': destination, destination: record.id})
            with self._renders(record) as render:
                self.assertEqual(self._call(self.CALLED), HELLO)
            render.assert_called_once()

    def test_a_number_without_a_destination_says_so(self):
        self._number()
        self.assertIn('not configured', self._call(self.CALLED))

    def test_an_unknown_number_says_so(self):
        self.assertIn('not found', self._call('+15559999999'))

    def test_another_destination_replaces_the_first(self):
        number = self._number(destination='callflow', callflow=self._callflow().id)
        number.write({'destination': 'user'})
        self.assertFalse(number.callflow)
