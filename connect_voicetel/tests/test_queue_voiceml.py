# -*- coding: utf-8 -*-
"""A VoiceTel caller in a queue, with the VoiceML transport mocked.

The caller is parked in the task's room, every ready agent is rung into it,
the first agent to join wins and the others are removed, and the caller's
hangup, the winner's hangup and an overflow each end where the queue says.
No request leaves the test.
"""

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

import httpx
from voiceml import Client
from voiceml.exceptions import APITimeoutError, NotFoundError, ServerError
from voiceml.webhooks import compute_signature

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import HttpCase, TransactionCase, tagged

from odoo.addons.connect.tools import carrier as neutral
from odoo.addons.connect_voicetel.models.carrier import PROVING_PARAM
from odoo.addons.connect_voicetel.models.queue_number import QUEUE_REFUSED
from odoo.addons.connect_voicetel.tools import signed_url

from .test_carrier_contract_voicetel import PROVABLE

AGENT_TARGET = 'sip:agent@hc.vml.voice.tel'
CALLER = '+15555550100'
DID = '+15555550199'


class VoiceTelQueueCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Settings = cls.env['connect.settings']
        Settings.set_param('voicetel_auto_sync', False)
        cls.env['ir.config_parameter'].sudo().set_param(
            'connect.api_url', 'https://odoo.example.com/')
        cls.Carrier = cls.env['connect.carrier']
        cls.tool = cls.env['connect.tool']._voicetel_system() or cls.env[
            'connect.tool'].create({'name': 'VoiceTel', 'adapter': 'voicetel'})
        cls.ready = cls.env.ref('connect.activity_ready')
        cls.queue = cls.env['connect.queue'].create({
            'name': 'VoiceTel Q', 'task_channel': 'voice',
            'strategy': 'ring_all', 'reservation_timeout_seconds': 30,
            'record_calls': True,
        })
        cls.number = cls.env['connect.voicetel.number'].create({
            'phone_number': DID, 'destination': 'queue', 'queue': cls.queue.id,
        })

    def setUp(self):
        super().setUp()
        self.client = MagicMock(name='voiceml-client')
        legs = iter('CAleg%d' % n for n in range(1, 50))
        self.client.calls.create.side_effect = (
            lambda request: SimpleNamespace(sid=next(legs)))
        self.client.conferences.create_participant.return_value = SimpleNamespace(
            call_sid='CAsupervisor')
        for name, value in (
                ('_voicetel_client', lambda carrier, **options: self.client),
                ('_carrier_agent_targets_voicetel',
                 lambda carrier, user: [AGENT_TARGET])):
            patcher = patch.object(type(self.Carrier), name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def open_proving(self):
        self.env['ir.config_parameter'].sudo().set_param(
            PROVING_PARAM, ','.join(sorted(PROVABLE)))

    def make_agent(self, login, queue=None):
        odoo_user = self.env['res.users'].create({
            'name': login, 'login': '%s@example.com' % login})
        connect_user = self.env['connect.user'].with_context(
            no_voicetel_create=True).create({
                'user': odoo_user.id, 'voicetel_sip_enabled': False})
        agent = self.env['connect.agent'].create({'connect_user_id': connect_user.id})
        self.env['connect.agent.queue'].create({
            'agent_id': agent.id, 'queue_id': (queue or self.queue).id})
        if agent.activity_id != self.ready:
            agent.set_activity(self.ready.id)
        return agent

    def answer(self, leg):
        """The document agent leg `leg` runs once its phone is answered."""
        reservation = self.env['connect.channel'].sudo().search(
            [('sid', '=', leg)]).reservation_id
        return self.Carrier.sudo()._voicetel_agent_answer(reservation, leg)

    def inbound(self, sid='CAcaller'):
        """The caller of leg `sid` dials the number; each offer's dial, which
        a queue job runs in production, runs here at once."""
        markup = self.number.render({
            'CallSid': sid, 'From': CALLER, 'To': DID, 'Called': DID,
            'Direction': 'inbound', 'CallStatus': 'ringing'})
        offered = self.env['connect.task.reservation'].sudo().search([
            ('task_id.caller_sid', '=', sid), ('state', '=', 'offered')], order='id')
        for reservation in offered:
            self.env['connect.dispatcher']._dial_agent_for_reservation(reservation)
        return markup

    def holding_task(self, sid, queue, held_seconds=0):
        """A task holding in `queue` on VoiceTel for `held_seconds`."""
        return self.env['connect.task'].sudo().create({
            'queue_id': queue.id, 'caller_sid': sid, 'caller_number': CALLER,
            'state': 'pending', 'tool_id': self.tool.id,
            'entered_at': fields.Datetime.now() - timedelta(seconds=held_seconds)})

    def room_event(self, event, leg, room='CFroom', task=None):
        params = {'StatusCallbackEvent': event, 'CallSid': leg,
                  'ConferenceSid': room,
                  'FriendlyName': (task or self.task).conference_name}
        return self.env['connect.task'].on_carrier_event(
            'voicetel', self.Carrier.carrier_event('voicetel', params))

    def leg_status(self, sid, status):
        return self.env['connect.channel'].on_voicetel_call_status({
            'CallSid': sid, 'CallStatus': status, 'Caller': CALLER,
            'Called': DID, 'To': DID, 'Direction': 'inbound', 'CallDuration': '5'})

    def commit_carrier_work(self):
        """Run the carrier requests waiting for the commit, and only those."""
        waiting = [act for act in self.env.cr.postcommit._funcs
                   if act.__module__ == self.Carrier._voicetel_after_commit.__func__.__module__]
        self.env.cr.postcommit.clear()
        for act in waiting:
            act()

    def updates(self):
        """(sid, status or document) of every live-call update sent."""
        return [(args[0], args[1].status or args[1].twiml)
                for args, _kw in self.client.calls.update.call_args_list]


@tagged('post_install', '-at_install')
class TestVoiceTelQueue(VoiceTelQueueCase):

    def test_number_refuses_a_queue_until_the_room_is_proven(self):
        with self.assertLogs('odoo.addons.connect_voicetel.models.queue_number', 'WARNING'):
            self.assertEqual(self.inbound('CArefused'), QUEUE_REFUSED)
        self.assertFalse(self.env['connect.task'].sudo().search(
            [('caller_sid', '=', 'CArefused')]))
        self.client.calls.create.assert_not_called()

    def test_caller_is_parked_and_every_ready_agent_rung(self):
        self.open_proving()
        self.make_agent('vtq_a1')
        self.make_agent('vtq_a2')
        markup = self.inbound()
        task = self.env['connect.task'].sudo().search([('caller_sid', '=', 'CAcaller')])
        self.assertEqual(task.provider, 'voicetel')
        self.assertIn('<Conference startConferenceOnEnter="false" '
                      'endConferenceOnExit="true" beep="false" '
                      'waitUrl="https://odoo.example.com/voicetel/webhook/queue/%d/hold" '
                      'statusCallback="https://odoo.example.com/voicetel/webhook/queue/room_status" '
                      'statusCallbackEvent="start end join leave" '
                      'statusCallbackMethod="POST">%s</Conference>'
                      % (self.queue.id, task.conference_name), markup)
        self.assertEqual(self.client.calls.create.call_count, 2)
        for args, _kw in self.client.calls.create.call_args_list:
            request = args[0]
            self.assertEqual(request.to, AGENT_TARGET)
            self.assertEqual(request.from_, CALLER)
            self.assertEqual(request.timeout, 30)
            self.assertEqual(request.status_callback,
                             'https://odoo.example.com/voicetel/webhook/callstatus')
        legs = self.env['connect.channel'].sudo().search([('queue_entry_id', '=', task.id)])
        self.assertEqual(sorted(legs.mapped('sid')), ['CAleg1', 'CAleg2'])
        self.assertEqual(
            {args[0].twiml.partition('?>')[2]
             for args, _kw in self.client.calls.create.call_args_list},
            {'<Response><Redirect method="POST">https://odoo.example.com/voicetel/'
             'webhook/queue/agent/%d</Redirect></Response>' % reservation.id
             for reservation in legs.reservation_id})
        for leg in ('CAleg1', 'CAleg2'):
            markup = self.answer(leg)
            self.assertIn('startConferenceOnEnter="true" endConferenceOnExit="false"', markup)
            self.assertIn('record="record-from-answer"', markup)
            self.assertIn('>%s</Conference>' % task.conference_name, markup)
        self.assertTrue(all(legs.mapped('is_queue_agent_dial')))
        self.assertEqual(len(legs.mapped('reservation_id')), 2)

    def _ring_two(self):
        self.open_proving()
        self.make_agent('vtq_w1')
        self.make_agent('vtq_w2')
        self.inbound()
        self.task = self.env['connect.task'].sudo().search([('caller_sid', '=', 'CAcaller')])
        return self.task

    def test_first_agent_to_join_wins_and_the_other_is_removed(self):
        task = self._ring_two()
        self.assertFalse(self.room_event('start', 'CAcaller'))
        self.assertEqual(self.room_event('join', 'CAcaller'), 'joined')
        self.assertEqual(self.room_event('participant-join', 'CAleg1'), 'agent_won')
        task.invalidate_recordset()
        self.assertEqual(task.state, 'assigned')
        self.assertEqual(task.conference_sid, 'CFroom')
        args = self.client.conferences.update_participant.call_args.args
        self.assertEqual(args[:2], ('CFroom', 'CAleg1'))
        self.assertIs(args[2].muted, False)
        # The other agent's ringing leg is ended once the accept commits.
        self.assertNotIn(('CAleg2', 'completed'), self.updates())
        self.commit_carrier_work()
        self.assertIn(('CAleg2', 'completed'), self.updates())
        # Had it answered before the cancel landed, it is removed from the room.
        self.assertEqual(self.room_event('join', 'CAleg2'), 'agent_dropped')
        self.client.conferences.kick_participant.assert_called_once_with('CFroom', 'CAleg2')

    def test_winner_hangup_ends_the_room_and_the_call(self):
        self._ring_two()
        self.room_event('join', 'CAleg1')
        self.leg_status('CAleg1', 'completed')
        self.client.conferences.end.assert_not_called()
        self.commit_carrier_work()
        self.client.conferences.end.assert_called_once_with('CFroom')
        reservation = self.env['connect.channel'].sudo().search(
            [('sid', '=', 'CAleg1')]).reservation_id
        self.assertEqual((reservation.state, reservation.outcome), ('closed', 'completed'))

    def test_caller_hangup_while_agents_ring_abandons(self):
        task = self._ring_two()
        self.leg_status('CAcaller', 'completed')
        task.invalidate_recordset()
        self.assertEqual(task.state, 'abandoned')
        self.assertFalse(self.updates())
        self.commit_carrier_work()
        self.assertEqual(
            sorted(sid for sid, status in self.updates() if status == 'completed'),
            ['CAleg1', 'CAleg2'])
        self.client.conferences.end.assert_not_called()

    def test_caller_leaving_the_room_abandons_once(self):
        task = self._ring_two()
        self.assertEqual(self.room_event('leave', 'CAcaller'), 'abandoned')
        self.assertFalse(self.room_event('participant-leave', 'CAcaller'))
        task.invalidate_recordset()
        self.assertEqual(task.state, 'abandoned')

    def test_cancelled_spelling_closes_an_unanswered_leg(self):
        self._ring_two()
        legs = self.env['connect.channel'].sudo().search(
            [('queue_entry_id', '=', self.task.id)])
        self.leg_status('CAleg1', 'cancelled')
        self.assertEqual(legs.filtered(lambda c: c.sid == 'CAleg1').status, 'canceled')

    def test_holding_caller_hears_place_and_is_asked_again(self):
        self.open_proving()
        self.inbound('CAhold')
        task = self.env['connect.task'].sudo().search([('caller_sid', '=', 'CAhold')])
        program = self.queue.on_hold('voicetel', task)
        body, _mimetype = self.Carrier.carrier_render('voicetel', program)
        self.assertIn('<Say>You are next in line.</Say>', body)
        self.assertIn('<Pause length="20" />', body)
        self.assertIn('<Redirect method="POST">https://odoo.example.com/voicetel/'
                      'webhook/queue/%d/hold</Redirect>' % self.queue.id, body)
        self.client.calls.update.assert_not_called()

    def test_hold_past_the_maximum_overflows_to_voicemail(self):
        self.open_proving()
        queue = self.env['connect.queue'].create({
            'name': 'VoiceTel overflow Q', 'task_channel': 'voice',
            'max_wait_time': 30, 'overflow_action': 'voicemail'})
        task = self.holding_task('CAlong', queue, held_seconds=90)
        task._ensure_conference_name()
        queue.on_hold('voicetel', task)
        self.assertEqual(task.state, 'timed_out')
        self.assertTrue(task.caller_redirected_at)
        (sid, document), = self.updates()
        self.assertEqual(sid, 'CAlong')
        self.assertIn('<Record maxLength="120" finishOnKey="#" playBeep="true" '
                      'recordingStatusCallback="https://odoo.example.com/voicetel/'
                      'webhook/vm_recordingstatus"', document)
        self.assertTrue(document.endswith('<Hangup /></Response>'))

    def test_move_says_whether_voicetel_refused_or_did_not_answer(self):
        self.open_proving()
        queue = self.queue
        task = self.holding_task('CAmove', queue)
        options = []
        with patch.object(
                type(self.Carrier), '_voicetel_client',
                lambda carrier, **kw: options.append(kw) or self.client), \
                self.assertLogs('odoo.addons.connect_voicetel.models.carrier', 'ERROR'):
            for error, moved in (
                    (NotFoundError('gone', status_code=404), False),
                    (APITimeoutError('slow', status_code=0), None),
                    (ServerError('down', status_code=503), None),
                    (None, True)):
                self.client.calls.update.side_effect = error
                self.assertIs(self.Carrier._carrier_redirect_leg_voicetel(
                    task, 'overflow', (neutral.Hangup(),)), moved)
        self.assertEqual(options, [{'timeout': 5, 'max_retries': 0}] * 4)

    def test_callback_offer_is_not_made_on_voicetel(self):
        """VoiceTel places no call back to the caller, so the queue keeps
        the caller holding instead of offering a callback."""
        self.open_proving()
        self.inbound('CAoffer')
        task = self.env['connect.task'].sudo().search([('caller_sid', '=', 'CAoffer')])
        with patch.object(type(self.queue), '_hold_decision',
                          return_value='callback_offer'):
            program = self.queue.on_hold('voicetel', task)
        self.assertEqual(program[-1], neutral.Redirect(event='hold:%d' % self.queue.id))
        self.client.calls.update.assert_not_called()

    def test_supervisor_listens_muted_and_barges_audible(self):
        task = self._ring_two()
        self.room_event('join', 'CAleg1')
        supervisor = self.make_agent('vtq_sup')
        self.env['connect.voicetel.outgoing_callerid'].sudo().with_context(
            no_voicetel_create=True, skip_voicetel_sync=True).create({
                'friendly_name': 'Main', 'number': '+15555550111',
                'callerid_type': 'number', 'is_default': True})
        Voice = self.env['connect.channel.handler.voice']
        self.assertEqual(Voice._add_participant(task, supervisor, 'monitor'), 'CAsupervisor')
        room, request = self.client.conferences.create_participant.call_args.args
        self.assertEqual(room, 'CFroom')
        self.assertEqual((request.to, request.label, request.muted, request.from_),
                         (AGENT_TARGET, 'supervisor', True, '+15555550111'))
        self.assertEqual(request.status_callback,
                         'https://odoo.example.com/voicetel/webhook/queue/supervisor_status')
        Voice._add_participant(task, supervisor, 'barge')
        self.assertIs(self.client.conferences.create_participant.call_args.args[1].muted,
                      False)
        with self.assertRaisesRegex(UserError, 'does not offer supervise whisper'):
            Voice._add_participant(task, supervisor, 'coach')

    def test_room_events_read_in_both_spellings(self):
        for short, long_, kind in (
                ('start', 'conference-start', 'room_started'),
                ('end', 'conference-end', 'room_ended'),
                ('join', 'participant-join', 'participant_joined'),
                ('leave', 'participant-leave', 'participant_left')):
            for raw in (short, long_):
                event = self.Carrier.carrier_event(
                    'voicetel', {'StatusCallbackEvent': raw, 'FriendlyName': 'r'})
                self.assertEqual(event.kind, kind, raw)

    def test_uuid_call_sid_reads_as_the_rest_identifier(self):
        event = self.Carrier.carrier_event('voicetel', {
            'CallSid': '0f8e2b6e-6d1a-4c47-9a4e-1c2d3e4f5a6b', 'CallStatus': 'completed'})
        self.assertEqual(event.leg_ref, 'CA0f8e2b6e6d1a4c479a4e1c2d3e4f5a6b')
        self.assertEqual(event.outcome, 'completed')


class FakeVoiceML:
    """VoiceTel's REST API as the SDK reaches it over HTTP.

    A placed call rings until the test answers it. Only a member who joined a
    room can be removed from it; anyone else is a 404.
    """

    def __init__(self):
        self.requests = []
        self.calls = {}
        self.joined = set()

    def client(self):
        return Client(account_sid='AC' + '0' * 32, api_key='synthetic', max_retries=0,
                      base_url='https://voiceml.example.com',
                      http_client=httpx.Client(transport=httpx.MockTransport(self)))

    def __call__(self, request):
        form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        path = request.url.path.removesuffix('.json')
        self.requests.append((request.method, path, form))
        tail = path.split('/')
        if tail[-1] == 'Calls':
            sid = 'CAleg%d' % (len(self.calls) + 1)
            self.calls[sid] = 'ringing'
            return httpx.Response(201, json={'sid': sid, 'status': 'queued'})
        if tail[-2] == 'Calls' and self.calls.get(tail[-1]) in ('ringing', 'in-progress'):
            self.calls[tail[-1]] = form['Status']
            return httpx.Response(200, json={'sid': tail[-1], 'status': form['Status']})
        if tail[-2] == 'Participants' and tail[-1] in self.joined:
            if request.method == 'DELETE':
                return httpx.Response(204)
            return httpx.Response(200, json={'call_sid': tail[-1], 'status': 'connected'})
        return httpx.Response(404, json={'code': 20404, 'message': 'not found', 'status': 404})

    def removals(self):
        return [path for method, path, _form in self.requests if method == 'DELETE']


@tagged('post_install', '-at_install')
class TestVoiceTelLateAgent(VoiceTelQueueCase):
    """An agent who answers too late is hung up, never left in a room alone."""

    HANGUP = '<Response><Hangup /></Response>'

    def setUp(self):
        super().setUp()
        self.voiceml = FakeVoiceML()
        self.client = self.voiceml.client()
        self.open_proving()
        self.make_agent('vtl_a1')
        self.make_agent('vtl_a2')
        self.inbound()
        self.task = self.env['connect.task'].sudo().search([('caller_sid', '=', 'CAcaller')])
        self.assertEqual(self.voiceml.calls, {'CAleg1': 'ringing', 'CAleg2': 'ringing'})

    def join(self, leg):
        self.voiceml.calls[leg] = 'in-progress'
        self.voiceml.joined.add(leg)
        return self.room_event('join', leg)

    def assertHungUp(self, markup):
        self.assertTrue(markup.endswith(self.HANGUP), markup)
        self.assertNotIn('Conference', markup)
        self.assertNotIn('record', markup)

    def test_agent_who_answers_while_the_caller_holds_joins(self):
        self.assertIn('>%s</Conference>' % self.task.conference_name, self.answer('CAleg1'))

    def test_answer_after_the_caller_hung_up_ends_the_leg(self):
        self.leg_status('CAcaller', 'completed')
        self.assertEqual(self.task.state, 'abandoned')
        self.assertHungUp(self.answer('CAleg1'))

    def test_answer_after_the_caller_went_to_voicemail_ends_the_leg(self):
        self.queue.overflow_action = 'voicemail'
        self.voiceml.calls['CAcaller'] = 'in-progress'
        with patch.object(FakeVoiceML, '__call__', return_value=httpx.Response(
                200, json={'sid': 'CAcaller', 'status': 'in-progress'})):
            self.task._overflow()
        self.assertEqual(self.task.state, 'timed_out')
        self.assertHungUp(self.answer('CAleg1'))

    def test_ringing_loser_is_ended_as_a_call_and_cannot_join_late(self):
        self.assertEqual(self.join('CAleg1'), 'agent_won')
        self.assertEqual(self.voiceml.calls['CAleg2'], 'ringing')
        self.commit_carrier_work()
        self.assertEqual(self.voiceml.calls['CAleg2'], 'completed')
        self.assertFalse(self.voiceml.removals())
        self.assertHungUp(self.answer('CAleg2'))

    def test_winner_asking_again_stays_with_the_caller(self):
        self.join('CAleg1')
        self.assertIn('>%s</Conference>' % self.task.conference_name, self.answer('CAleg1'))
        self.voiceml.requests.clear()
        self.room_event('join', 'CAleg1')
        self.assertFalse(self.voiceml.requests)
        reservation = self.env['connect.channel'].sudo().search(
            [('sid', '=', 'CAleg1')]).reservation_id
        for other in ('CAleg2', 'CAunknown', None):
            self.assertHungUp(self.Carrier.sudo()._voicetel_agent_answer(reservation, other))
        self.leg_status('CAcaller', 'completed')
        self.assertHungUp(self.answer('CAleg1'))

    def test_caller_gone_as_the_agent_joins_ends_the_agent_leg(self):
        """The caller's end arrives after the agent joined: the agent may be
        alone in a new room, which the caller's exit does not end."""
        self.assertEqual(self.join('CAleg1'), 'agent_won')
        self.leg_status('CAcaller', 'completed')
        self.commit_carrier_work()
        self.assertEqual(self.voiceml.calls['CAleg1'], 'completed')
        self.assertEqual(self.task.state, 'completed')

    def test_no_request_is_sent_before_the_commit_or_after_a_rollback(self):
        self.join('CAleg1')
        self.voiceml.requests.clear()
        self.leg_status('CAcaller', 'completed')
        self.assertFalse(self.voiceml.requests)
        # A rollback clears the work that waited for the commit.
        self.env.cr.postcommit.clear()
        self.commit_carrier_work()
        self.assertFalse(self.voiceml.requests)

    def test_a_refused_end_is_logged_without_the_caller_number(self):
        self.join('CAleg1')
        self.leg_status('CAcaller', 'completed')
        self.voiceml.calls['CAleg1'] = 'completed'
        with self.assertLogs('odoo.addons.connect_voicetel.models.carrier', logging.INFO) as logged:
            self.commit_carrier_work()
        output = '\n'.join(logged.output)
        self.assertIn('event=voicetel_leg_end_failed sid=CAleg1 status=completed error=NotFoundError', output)
        self.assertIn('event=agent_leg_of_gone_caller sid=CAleg1 ended=False', output)
        self.assertNotIn(CALLER.lstrip('+'), output)

    def test_agent_leg_already_over_is_left_alone(self):
        self.join('CAleg1')
        self.leg_status('CAleg1', 'completed')
        self.commit_carrier_work()
        self.voiceml.requests.clear()
        self.leg_status('CAcaller', 'completed')
        self.commit_carrier_work()
        self.assertFalse(self.voiceml.requests)


@tagged('post_install', '-at_install')
class TestVoiceTelQueueWebhooks(HttpCase):
    """The queue routes go through the real controller, signed as VoiceML
    signs them: X-Twilio-Signature keyed by the account API key."""

    KEY = 'queue-test-key'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Settings = cls.env['connect.settings']
        Settings.set_param('voicetel_api_key', cls.KEY)
        Settings.set_param('voicetel_verify_requests', True)
        Settings.set_param('voicetel_auto_sync', False)
        cls.queue = cls.env['connect.queue'].create({
            'name': 'VoiceTel HTTP Q', 'task_channel': 'voice'})
        cls.env['ir.config_parameter'].sudo().set_param(
            PROVING_PARAM, ','.join(sorted(PROVABLE)))

    def _post(self, path, params, key=KEY):
        url = signed_url(self.base_url() + path)
        headers = {'X-Twilio-Signature': compute_signature(key, url, params)}
        return self.url_open(path, data=params, headers=headers)

    def test_signed_hold_answers_the_hold_loop(self):
        path = '/voicetel/webhook/queue/%d/hold' % self.queue.id
        response = self._post(path, {'CallSid': 'CAhttp', 'From': CALLER})
        self.assertEqual(response.status_code, 200)
        self.assertIn('<Redirect method="POST">', response.text)
        self.assertIn(path, response.text)
        task = self.env['connect.task'].sudo().search([('caller_sid', '=', 'CAhttp')])
        self.assertEqual(task.queue_id, self.queue)

    def test_wrongly_signed_hold_is_refused(self):
        path = '/voicetel/webhook/queue/%d/hold' % self.queue.id
        with self.assertLogs('odoo.addons.connect_voicetel.models.carrier', 'ERROR'):
            response = self._post(path, {'CallSid': 'CAforged'}, key='other-key')
        self.assertIn('Invalid VoiceTel request!', response.text)
        self.assertFalse(self.env['connect.task'].sudo().search(
            [('caller_sid', '=', 'CAforged')]))

    def _offer(self):
        user = self.env['res.users'].create({'name': 'vth', 'login': 'vth@example.com'})
        connect_user = self.env['connect.user'].with_context(no_voicetel_create=True).create(
            {'user': user.id, 'voicetel_sip_enabled': False})
        agent = self.env['connect.agent'].create({'connect_user_id': connect_user.id})
        task = self.env['connect.task'].sudo().create({
            'queue_id': self.queue.id, 'caller_sid': 'CAoffered', 'state': 'pending'})
        return self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id, 'agent_id': agent.id,
            'timeout_at': fields.Datetime.now() + timedelta(seconds=30)})

    def test_signed_agent_answer_joins_until_the_caller_is_gone(self):
        reservation = self._offer()
        path = '/voicetel/webhook/queue/agent/%d' % reservation.id
        response = self._post(path, {'CallSid': 'CAagent'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('>%s</Conference>' % reservation.task_id.conference_name, response.text)
        reservation.task_id.state = 'abandoned'
        self.env.flush_all()
        response = self._post(path, {'CallSid': 'CAagent'})
        self.assertTrue(response.text.endswith('<Response><Hangup /></Response>'))

    def test_signed_repeat_from_the_winning_leg_joins_again(self):
        reservation = self._offer()
        reservation.write({'state': 'accepted',
                           'agent_call_sid': 'CA4cf3d5c525734e44ba2cb2fdca1967c8'})
        reservation.task_id.state = 'assigned'
        self.env.flush_all()
        path = '/voicetel/webhook/queue/agent/%d' % reservation.id
        response = self._post(path, {'CallSid': '4cf3d5c5-2573-4e44-ba2c-b2fdca1967c8'})
        self.assertIn('>%s</Conference>' % reservation.task_id.conference_name, response.text)
        response = self._post(path, {'CallSid': 'CAother'})
        self.assertTrue(response.text.endswith('<Response><Hangup /></Response>'))

    def test_wrongly_signed_agent_answer_is_refused(self):
        with self.assertLogs('odoo.addons.connect_voicetel.models.carrier', 'ERROR'):
            response = self._post('/voicetel/webhook/queue/agent/%d' % self._offer().id,
                                  {'CallSid': 'CAforged'}, key='other-key')
        self.assertIn('Invalid VoiceTel request!', response.text)
        self.assertNotIn('Conference', response.text)

    def test_mute_events_are_acknowledged_without_effect(self):
        with patch.object(type(self.env['connect.task']), 'on_carrier_event') as handled:
            response = self._post('/voicetel/webhook/queue/room_status', {
                'StatusCallbackEvent': 'mute', 'FriendlyName': 'task-x-1',
                'CallSid': 'CAmuted'})
        self.assertEqual(response.status_code, 200)
        handled.assert_not_called()
