"""Callflows on the fake carrier."""
from datetime import timedelta
import json
from unittest.mock import patch
from uuid import uuid4
from xml.etree.ElementTree import fromstring

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import new_test_user, tagged

from ..models.callflow import MAX_GROUP, MAX_STEPS
from ..models.number import _STORED_ROUTES
from ..tools.client import ProviderError
from ..tools.dial_policy import CONFIG_CAP, EMERGENCY, NOT_A_NUMBER, OUTSIDE_SCOPE, OWN_NUMBER, PREMIUM
from ..tools.policy import STAGE_FETCHES, STORED_FORWARDS_PER_HOUR, xml
from .fixtures import (
    BEARER, CALLER, INBOUND_CALLER, OTHER_CONFIG_NUMBER, SEAT, browser_seat, build_line, make_endpoint, script_fetch)
from .test_inbound import ON_LINE, SECOND_ON_LINE, InboundCase

FORWARD = '+13125550144'
SECOND_PHONE = 'second5074@sip.connect.invalid'
THIRD_PHONE = 'third5075@sip.connect.invalid'
NO_ANSWER = {'bridge_status': 'NO_ANSWER'}


class CallflowCase(InboundCase):
    def setUp(self):
        super().setUp()
        self.flows = self.env['connect.apidaze.callflow']
        self.second = self.person('flow_second', SECOND_PHONE)
        self.third = self.person('flow_third', THIRD_PHONE)
        self.flow = self.flows.create({'name': 'Sales', 'config_id': self.config.id})

    def person(self, login, phone):
        user = new_test_user(self.env, login=login, groups='base.group_user,connect.group_user')
        connect_user = self.env['connect.user'].create({'user': user.id})
        self.env['connect.user.tool'].create({'user_id': connect_user.id, 'tool_id': self.config.tool_id.id, 'use': 'voice'})
        make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': user.id, 'endpoint_type': 'sipaccount',
            'identity': phone, 'caller_id': CALLER, 'approved': True})
        return user

    def steps(self, *steps):
        """Give the number a callflow of these steps, in order."""
        made = self.env['connect.apidaze.callflow.step']
        for index, step in enumerate(steps):
            made |= made.create(dict(step, callflow_id=self.flow.id, sequence=index))
        self.number.callflow_id = self.flow
        return made

    def ring(self, user):
        return {'kind': 'person', 'user_id': user.id}

    def group(self, *users):
        return {'kind': 'group', 'user_ids': [(6, 0, [user.id for user in users])]}

    def forward(self, target=FORWARD):
        return {'kind': 'forward', 'forward_to': target}

    def next_fetch(self, sid, **extra):
        return self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER, **(extra or NO_ANSWER)))

    def tags(self, script):
        return [child.tag for child in fromstring(script).find('work')]

    def rung(self, script):
        return [child.text for child in fromstring(script).find('work').find('dial')]


@tagged('post_install', '-at_install')
class TestCallflow(CallflowCase):
    def test_a_forward_first_step_parks_then_forwards(self):
        self.steps(self.forward(), self.ring(self.second))
        carrier = self.carrier()
        sid = carrier.receive(OTHER_CONFIG_NUMBER)
        carrier.wait_for_script(sid)
        params = script_fetch(sid, OTHER_CONFIG_NUMBER)
        script = self.fetch(params)
        self.assertTrue(self.held(script))
        self.assertNotIn(FORWARD[1:], script)
        self.assertEqual((self.row(sid).state, self.row(sid).forward_legs), ('parked', 0))
        self.assertFalse(carrier.requests)
        carrier.hold(sid)
        script = self.fetch(params)
        self.assertEqual(self.tags(script), ['dial'])
        self.assertEqual(self.rung(script), [FORWARD[1:]])
        row = self.row(sid)
        self.assertEqual((row.state, row.stage, row.forward_legs, row.forwarded_to), ('open', 0, 1, FORWARD))
        self.assertEqual(self.rung(self.next_fetch(sid)), [SECOND_PHONE])

    def test_the_stored_route_never_rings_a_browser_or_forwards_past_its_limit(self):
        self.steps(self.ring(self.second), self.forward(), self.ring(self.third))
        self.assertEqual(self.number.stored_route['seats'], [SECOND_PHONE, THIRD_PHONE])
        self.assertEqual(self.number.stored_route['forward'], FORWARD)
        rung = []
        today = self.config._calls_today()
        for _unused in range(STORED_FORWARDS_PER_HOUR + 1):
            script = self.numbers._stored_script(
                self.config.id, BEARER, script_fetch(str(uuid4()), OTHER_CONFIG_NUMBER))
            self.assertEqual(self.tags(script), ['dial'])
            rung.append(self.rung(script))
        self.assertEqual(rung[:-1], [[SECOND_PHONE, THIRD_PHONE, FORWARD[1:]]] * STORED_FORWARDS_PER_HOUR)
        self.assertEqual(rung[-1], [SECOND_PHONE, THIRD_PHONE])
        # Each forward is a leg on the application, counted where every other leg is, in every process.
        self.assertEqual(self.config._calls_today(), today + STORED_FORWARDS_PER_HOUR)
        # A person on a browser seat is never in it: with nobody else, the stored route takes a message.
        self.number.callflow_id = False
        self.endpoint.write({'approved': False})
        browser_seat(self.config, self.user, CALLER)
        self.assertEqual(self.number.stored_route['seats'], [])
        script = self.numbers._stored_script(self.config.id, BEARER, script_fetch(str(uuid4()), OTHER_CONFIG_NUMBER))
        self.assertEqual(self.tags(script), ['answer', 'speak', 'record', 'hangup'])
        self.assertNotIn('browser', script)

    def test_the_stored_route_is_read_as_the_steps_are_now(self):
        """The database answers first, with the route the steps make now, then the stored one. This process's
        copy, which may hold an older route and bearer hash, is used only when the database cannot answer."""
        self.steps(self.ring(self.second))
        _STORED_ROUTES[(self.env.cr.dbname, self.config.id, ON_LINE)] = ('0' * 64, {'seats': [THIRD_PHONE]})

        def fault():
            return self.numbers._stored_script(
                self.config.id, BEARER, script_fetch(str(uuid4()), OTHER_CONFIG_NUMBER))
        self.assertEqual(self.rung(fault()), [SECOND_PHONE])
        self.env.flush_all()
        self.env.cr.execute('UPDATE connect_apidaze_number SET stored_route=%s WHERE id=%s',
                            [json.dumps(dict(self.number.stored_route, seats=[THIRD_PHONE])), self.number.id])
        self.number.invalidate_recordset(['stored_route'])
        with patch.object(type(self.numbers), '_route_snapshot', side_effect=RuntimeError('fault')):
            self.assertEqual(self.rung(fault()), [THIRD_PHONE])
        _STORED_ROUTES[(self.env.cr.dbname, self.config.id, ON_LINE)] = (
            self.config.callback_hash, dict(self.number.stored_route, seats=[SECOND_PHONE, THIRD_PHONE]))
        with patch.object(type(self.intents), '_transaction', side_effect=RuntimeError('fault')):
            self.assertEqual(self.rung(fault()), [SECOND_PHONE, THIRD_PHONE])

    def stored_fetch(self, sid=None, **extra):
        """A fetch Connect could not answer, as the route's fault branch answers it."""
        return self.numbers._stored_script(
            self.config.id, BEARER, script_fetch(sid or str(uuid4()), OTHER_CONFIG_NUMBER, **extra))

    def test_a_stored_forward_counts_toward_the_daily_limit(self):
        self.steps(self.forward())
        self.config.calls_per_config_day = self.config._calls_today() + 1
        self.assertEqual(self.rung(self.stored_fetch()), [FORWARD[1:]])
        self.assertEqual(self.config._calls_today(), self.config.calls_per_config_day)
        self.assertEqual(self.tags(self.stored_fetch()), ['answer', 'speak', 'record', 'hangup'])

    def test_a_stored_dial_nobody_took_takes_a_message_after_the_fault_clears(self):
        """The fetch after a stored dial is answered by the stored route, whether or not Connect can answer again."""
        self.steps(self.ring(self.second))
        carrier = self.carrier()
        sid = carrier.receive(OTHER_CONFIG_NUMBER)
        self.assertEqual(self.rung(self.stored_fetch(sid)), [SECOND_PHONE])
        row = self.row(sid)
        self.assertEqual((row.state, row.ending, row.ledger_done, row.voicemail), ('closed', 'stored', True, False))
        # The fault has cleared: the dial nobody took takes a message, any other ending hangs up, and nobody
        # asks the carrier.
        self.assertEqual(self.tags(self.next_fetch(sid)), ['answer', 'speak', 'record', 'hangup'])
        self.assertTrue(self.row(sid).voicemail)
        self.assertEqual(self.next_fetch(sid, bridge_status='SUCCESS'), xml())
        self.assertFalse(carrier.requests)
        # The message reaches the history once, kept with the call, for the person the number rings.
        self.assertEqual(self.tags(self.next_fetch(sid)), ['answer', 'speak', 'record', 'hangup'])
        self.rows._cron_look()
        row = self.row(sid)
        call = self.env['connect.channel'].search([('sid', '=', sid)]).call
        self.assertEqual((row.ledger_done, row.user_id, call.apidaze_recording_id.kind), (True, self.user, 'voicemail'))
        self.assertTrue(call.apidaze_recording_id._may_hear(self.user))
        self.assertEqual(self.tags(self.next_fetch(sid)), ['answer', 'speak', 'record', 'hangup'])
        self.assertTrue(self.row(sid).ledger_done)

    def test_a_message_the_stored_route_takes_at_once_reaches_the_history(self):
        """With no phone and no forward, the stored route takes a message on its first answer. That call is
        written to the history with the message kept, though nobody here rang it."""
        self.number.write({'callflow_id': False, 'voicemail': True})
        sid = str(uuid4())
        self.assertEqual(self.tags(self.stored_fetch(sid)), ['answer', 'speak', 'record', 'hangup'])
        row = self.row(sid)
        self.assertEqual((row.state, row.ending, row.voicemail, row.ledger_done), ('closed', 'stored', True, False))
        self.rows._cron_look()
        call = self.env['connect.channel'].search([('sid', '=', sid)]).call
        self.assertEqual(call.apidaze_recording_id.kind, 'voicemail')

    def test_a_call_the_stored_route_took_on_a_later_step_stays_on_it(self):
        """A GET that cannot answer on a later step hands the call to the stored route, which takes a message for the
        dial nobody took. Once the GET can answer again, the call's next fetch is still the stored route's, not the
        callflow's next step. The call stays open, so it still reaches the history."""
        self.steps(self.ring(self.second), self.ring(self.third))
        carrier = self.carrier()
        sid, script = self.incoming(carrier)
        self.assertEqual(self.rung(script), [SECOND_PHONE])
        with patch.object(carrier, '_get', side_effect=ProviderError('unreachable')):
            self.assertEqual(self.tags(self.next_fetch(sid)), ['answer', 'speak', 'record', 'hangup'])
        row = self.row(sid)
        self.assertEqual((row.state, row.stage, row.voicemail, bool(row.stored_at)), ('open', 0, True, True))
        gets = len(carrier.sent('GET'))
        self.assertEqual(self.tags(self.next_fetch(sid)), ['answer', 'speak', 'record', 'hangup'])
        self.assertEqual((len(carrier.sent('GET')), self.row(sid).stage), (gets, 0))
        carrier.hang_up(sid)
        self.rows._cron_look()
        self.assertEqual(self.row(sid).ending, 'gone')
        self.assertTrue(self.env['connect.channel'].search_count([('sid', '=', sid)]))

    def test_the_stored_route_follows_people_their_groups_and_their_voice_rows(self):
        """Who may take a call is read from their account, groups and voice rows, so a change there rewrites it."""
        self.steps(self.group(self.second, self.third))

        def seats():
            self.number.invalidate_recordset(['stored_route'])
            return self.number.stored_route['seats']
        self.assertEqual(seats(), [SECOND_PHONE, THIRD_PHONE])
        callers = self.env.ref('connect.group_user')
        callers.write({'user_ids': [(3, self.second.id)]})
        self.assertEqual(seats(), [THIRD_PHONE])
        self.second.write({'group_ids': [(4, callers.id)]})
        self.assertEqual(seats(), [SECOND_PHONE, THIRD_PHONE])
        voice = self.env['connect.user.tool'].search([('user_id.user', '=', self.third.id)])
        voice.write({'role': 'backup'})
        self.assertEqual(seats(), [SECOND_PHONE])
        voice.write({'role': 'active'})
        self.assertEqual(seats(), [SECOND_PHONE, THIRD_PHONE])
        voice.unlink()
        self.assertEqual(seats(), [SECOND_PHONE])
        self.config.tool_id.write({'active': False})
        self.assertEqual(seats(), [])

    def test_a_step_can_say_whether_it_rings_for_someone_who_cannot_read_steps(self):
        """Whoever triggers the recompute, the step is read with the authority that owns it."""
        step = self.steps(self.forward())
        viewer = step.with_user(self.user)
        viewer.invalidate_recordset()
        self.assertFalse(viewer.trouble)

    def test_while_calling_is_off_the_stored_route_holds_only_the_first_step(self):
        """A later step waits on calling being turned on, so a fault cannot reach it either."""
        made = self.steps(self.ring(self.second), self.forward(), self.ring(self.third))
        self.config.write({'dial_enabled': False})
        self.assertEqual((self.number.stored_route['seats'], self.number.stored_route['forward']), ([SECOND_PHONE], ''))
        made[0].unlink()
        self.assertEqual((self.number.stored_route['seats'], self.number.stored_route['forward']), ([], FORWARD))

    # Writing one down
    def test_a_step_says_who_it_rings(self):
        steps = self.env['connect.apidaze.callflow.step']
        for values in ({'kind': 'person'}, {'kind': 'group'}, {'kind': 'forward'}):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                steps.create(dict(values, callflow_id=self.flow.id))

    def test_a_forward_passes_the_same_rules_as_a_number_you_dial(self):
        steps = self.env['connect.apidaze.callflow.step']
        for target, words in (('911', EMERGENCY), ('+19005550100', PREMIUM), ('3125550144', NOT_A_NUMBER),
                              ('+442071234567', OUTSIDE_SCOPE), (ON_LINE, OWN_NUMBER), ('+12025550101', OWN_NUMBER)):
            with self.subTest(target=target), self.assertRaises(ValidationError) as caught:
                steps.create({'kind': 'forward', 'forward_to': target, 'callflow_id': self.flow.id})
            self.assertEqual(str(caught.exception), words)
        step = steps.create({'kind': 'forward', 'forward_to': FORWARD, 'callflow_id': self.flow.id})
        with self.assertRaises(ValidationError):
            step.forward_to = '911'
        self.config.destination_scope = 'anywhere'
        steps.create({'kind': 'forward', 'forward_to': '+442071234567', 'callflow_id': self.flow.id})

    def test_only_people_in_its_company(self):
        elsewhere = self.env['res.company'].create({'name': 'Flow Elsewhere'})
        stranger = new_test_user(self.env, login='flow_stranger', company_id=elsewhere.id,
                                 company_ids=[(6, 0, elsewhere.ids)], groups='base.group_user')
        for step in (self.ring(stranger), self.group(self.second, stranger)):
            with self.subTest(step=step), self.assertRaises(ValidationError):
                self.env['connect.apidaze.callflow.step'].create(dict(step, callflow_id=self.flow.id))

    def test_it_has_limits(self):
        steps = self.env['connect.apidaze.callflow.step']
        crowd = [new_test_user(self.env, login='flow_crowd_%d' % index, groups='base.group_user')
                 for index in range(MAX_GROUP + 1)]
        with self.assertRaises(ValidationError):
            steps.create(dict(self.group(*crowd), callflow_id=self.flow.id))
        steps.create(dict(self.group(*crowd[:MAX_GROUP]), callflow_id=self.flow.id))
        with self.assertRaises(ValidationError):
            steps.create(dict(self.ring(self.user), callflow_id=self.flow.id, ring_seconds=-1))
        for _unused in range(MAX_STEPS - 1):
            steps.create(dict(self.ring(self.user), callflow_id=self.flow.id))
        with self.assertRaises(ValidationError):
            steps.create(dict(self.ring(self.user), callflow_id=self.flow.id))

    def test_a_number_uses_only_a_callflow_on_its_own_application(self):
        other_user = new_test_user(self.env, login='flow_other', groups='base.group_user,connect.group_user')
        other, _endpoint = build_line(self.env, other_user, bearer='c' * 43, api_key='flow-other-app')
        foreign = self.flows.create({'name': 'Theirs', 'config_id': other.id})
        with self.assertRaises(ValidationError):
            self.number.callflow_id = foreign
        with self.assertRaises(ValidationError):
            self.flow.config_id = other

    def test_a_callflow_in_use_stays_until_the_number_lets_go(self):
        self.steps(self.ring(self.user))
        with self.assertRaises(ValidationError):
            self.flow.unlink()
        self.number.callflow_id = False
        self.flow.unlink()

    def test_it_says_in_words_when_a_step_cannot_ring(self):
        person, group, forward = self.steps(self.ring(self.user), self.group(self.second), self.forward())
        for step in (person, group, forward):
            self.assertFalse(step.trouble)
        self.endpoint.approved = False
        self.env['connect.apidaze.endpoint'].search([('user_id', '=', self.second.id)]).approved = False
        self.config.calls_per_config_day = 1
        self.env['connect.apidaze.callflow.step'].invalidate_model(['trouble'])
        with patch.object(type(self.intents), '_calls_since', return_value=1):
            self.assertIn('Nobody here can take a call', person.trouble)
            self.assertIn('Nobody here can take a call', group.trouble)
            self.assertEqual(forward.trouble, CONFIG_CAP)

    def test_the_screen_has_no_warning_about_moving_on(self):
        arch = self.env.ref('connect_apidaze.view_connect_apidaze_callflow_form').arch
        self.assertNotIn('moves_on', arch)
        self.assertTrue(self.env.ref('connect_apidaze.menu_connect_apidaze_callflow').action)

    # Who can see it
    def test_only_an_administrator_of_its_company_touches_it(self):
        self.steps(self.ring(self.user))
        plain = new_test_user(self.env, login='flow_plain', groups='base.group_user,connect.group_user')
        for model in ('connect.apidaze.callflow', 'connect.apidaze.callflow.step'):
            with self.subTest(model=model), self.assertRaises(AccessError):
                self.env[model].with_user(plain).search([], limit=1)
        admin = new_test_user(self.env, login='flow_admin', groups='base.group_user,base.group_system')
        self.assertIn(self.flow, self.flows.with_user(admin).search([]))
        elsewhere = self.env['res.company'].create({'name': 'Flow Far Away'})
        outsider = new_test_user(self.env, login='flow_outsider', company_id=elsewhere.id,
                                 company_ids=[(6, 0, elsewhere.ids)], groups='base.group_user,base.group_system')
        self.assertFalse(self.flows.with_user(outsider).search([('id', '=', self.flow.id)]))
        self.assertFalse(self.env['connect.apidaze.callflow.step'].with_user(outsider).search(
            [('callflow_id', '=', self.flow.id)]))

    # A number with none
    def test_no_callflow_or_an_empty_one_rings_the_assigned_person_as_before(self):
        for flow in (False, self.flow):
            with self.subTest(flow=bool(flow)):
                self.number.callflow_id = flow
                carrier = self.carrier()
                sid, script = self.incoming(carrier)
                self.assertEqual(self.tags(script), ['dial', 'hangup'])
                self.assertEqual(self.rung(script), [SEAT])
                self.assertEqual(self.row(sid).route, [0])
                self.assertEqual(self.next_fetch(sid), xml())
                self.assertEqual(self.row(sid).stage, 0)
                self.assertEqual(len(carrier.sent('GET')), 1)
                carrier.stop()

    def test_a_callflow_replaces_the_assigned_person(self):
        self.steps(self.ring(self.second))
        sid, script = self.incoming(self.carrier())
        self.assertEqual(self.rung(script), [SECOND_PHONE])
        row = self.row(sid)
        self.assertEqual((row.user_id, row.callflow_id, row.rung_user_ids), (self.second, self.flow, self.second))

    def test_when_no_step_can_ring_nobody_is_asked_and_the_assigned_person_is_not_rung_instead(self):
        self.steps(self.ring(self.second))
        self.env['connect.apidaze.endpoint'].search([('user_id', '=', self.second.id)]).approved = False
        carrier = self.carrier()
        sid, script = self.incoming(carrier)
        self.assert_nothing_happened(script, sid)
        self.assertFalse(carrier.requests)


@tagged('post_install', '-at_install')
class TestCallflowWalk(CallflowCase):
    # One step at a time
    def test_it_walks_person_group_forward_one_step_each_fetch(self):
        self.steps(self.ring(self.user), self.group(self.second, self.third), self.forward())
        carrier = self.carrier()
        sid, script = self.incoming(carrier)
        self.assertEqual(self.tags(script), ['dial'])
        self.assertEqual(self.rung(script), [SEAT])
        self.assertEqual(self.row(sid).stage, 0)

        script = self.next_fetch(sid)
        self.assertEqual(self.tags(script), ['dial'])
        self.assertEqual(self.rung(script), [SECOND_PHONE, THIRD_PHONE])
        self.assertEqual(self.row(sid).stage, 1)

        script = self.next_fetch(sid, bridge_status='BUSY')
        self.assertEqual(self.tags(script), ['dial', 'hangup'])
        self.assertEqual(self.rung(script), [FORWARD[1:]])
        self.assertEqual(fromstring(script).find('work').find('dial').get('caller-id-number'), OTHER_CONFIG_NUMBER)
        row = self.row(sid)
        self.assertEqual((row.stage, row.forward_legs, row.forwarded_to), (2, 1, FORWARD))
        self.assertTrue(row.forwarded_at)

        asked = len(carrier.sent('GET'))
        self.assertEqual(asked, 3)
        self.assertEqual(self.next_fetch(sid), xml())
        self.assertEqual(len(carrier.sent('GET')), asked)

    def test_everyone_rung_is_told_once_on_their_own_channel_and_a_forward_tells_nobody(self):
        self.steps(self.ring(self.user), self.group(self.second, self.third), self.forward())
        sid, _script = self.incoming(self.carrier())
        self.assertEqual([note[0] for note in self.notes], [self.user.partner_id])
        self.next_fetch(sid)
        self.assertEqual([note[0] for note in self.notes],
                         [self.user.partner_id, self.second.partner_id, self.third.partner_id])
        self.next_fetch(sid)
        self.assertEqual(len(self.notes), 3)
        self.assertEqual(self.notes[1][1]['title'], 'Ringing your phone')

    def test_the_history_names_everyone_rung(self):
        self.steps(self.ring(self.user), self.group(self.second, self.third))
        sid, _script = self.incoming(self.carrier())
        self.next_fetch(sid)
        call = self.env['connect.channel'].search([('sid', '=', sid)]).call
        self.assertEqual(self.row(sid).user_id, self.user)
        self.assertEqual(self.row(sid).rung_user_ids, self.user | self.second | self.third)
        self.assertEqual(call.called_users & (self.user | self.second | self.third),
                         self.user | self.second | self.third)
        self.assertEqual(call.direction, 'incoming')

    def test_a_forward_first_needs_no_person_and_still_reaches_the_history(self):
        self.steps(self.forward(), self.ring(self.second))
        carrier = self.carrier()
        sid, script = self.incoming(carrier)
        self.assertEqual(self.rung(script), [FORWARD[1:]])
        row = self.row(sid)
        self.assertFalse(row.user_id)
        self.assertFalse(row.endpoint_id)
        self.assertFalse(self.notes)
        channel = self.env['connect.channel'].search([('sid', '=', sid)])
        self.assertEqual(channel.apidaze_inbound_id, row)
        self.next_fetch(sid)
        row = self.row(sid)
        self.assertEqual((row.user_id, row.rung_user_ids), (self.second, self.second))
        self.assertEqual(row.endpoint_id.user_id, self.second)
        del carrier.calls[sid]
        self.rows._cron_look()
        self.assertEqual((self.row(sid).state, self.row(sid).ledger_done), ('closed', True))
        self.assertIn(self.second, channel.call.called_users)

    def test_each_step_moves_the_deadline_and_rings_only_as_long_as_it_may(self):
        self.config.ring_limit = 20
        self.steps(dict(self.ring(self.user), ring_seconds=5), dict(self.ring(self.second), ring_seconds=500))
        sid, script = self.incoming(self.carrier())
        self.assertEqual(fromstring(script).find('work').find('dial').get('timeout'), '5')
        first = self.row(sid).deadline
        self.row(sid).deadline = self.ago(0)
        script = self.next_fetch(sid)
        self.assertEqual(fromstring(script).find('work').find('dial').get('timeout'), '20')
        self.assertGreater(self.row(sid).deadline, fields.Datetime.now() + timedelta(seconds=20))
        self.assertGreater(self.row(sid).deadline, first - timedelta(seconds=15))

    def test_a_forward_rings_as_long_as_it_asks(self):
        self.steps(dict(self.forward(), ring_seconds=7))
        _sid, script = self.incoming(self.carrier())
        self.assertEqual(fromstring(script).find('work').find('dial').get('timeout'), '7')

    # What it passes by
    def test_a_step_that_cannot_ring_when_reached_is_passed_by(self):
        self.steps(self.ring(self.user), self.ring(self.second), self.ring(self.third))
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        self.env['connect.apidaze.endpoint'].search([('user_id', '=', self.second.id)]).approved = False
        self.assertEqual(self.rung(self.next_fetch(sid)), [THIRD_PHONE])
        self.assertEqual(self.row(sid).stage, 2)
        self.assertEqual(self.row(sid).rung_user_ids, self.user | self.third)

    def test_a_first_step_nobody_can_take_goes_straight_to_the_next(self):
        self.steps(self.ring(self.second), self.ring(self.user))
        self.env['connect.apidaze.endpoint'].search([('user_id', '=', self.second.id)]).approved = False
        sid, script = self.incoming(self.carrier())
        self.assertEqual(self.rung(script), [SEAT])
        self.assertEqual(self.tags(script), ['dial', 'hangup'])
        self.assertEqual(self.row(sid).stage, 1)

    def test_a_group_leaves_out_whoever_cannot_take_it(self):
        self.steps(self.group(self.user, self.second, self.third))
        self.env['connect.apidaze.endpoint'].search([('user_id', '=', self.second.id)]).approved = False
        sid, script = self.incoming(self.carrier())
        self.assertEqual(self.rung(script), [SEAT, THIRD_PHONE])
        self.assertEqual(self.row(sid).rung_user_ids, self.user | self.third)

    def test_a_forward_step_still_dials_the_number(self):
        self.steps(self.forward())
        _sid, script = self.incoming(self.carrier())
        dial = fromstring(script).find('work').find('dial')
        self.assertEqual([(child.tag, child.text) for child in dial], [('number', FORWARD[1:])])
        self.assertEqual(dial.get('caller-id-number'), OTHER_CONFIG_NUMBER)

    def test_a_forward_is_checked_again_at_the_moment_it_would_ring(self):
        for name, change in {
            'scope narrowed': lambda: self.flow.step_ids[1:].sudo().write({'forward_to': '+442071234567'}),
            'target now on the application': lambda: self.numbers._apply_listed(
                self.config, [ON_LINE, SECOND_ON_LINE, FORWARD]),
            'daily limit': lambda: (self.config.write({'calls_per_config_day': 1}), self.place()),
        }.items():
            with self.subTest(name=name), self.env.cr.savepoint() as savepoint:
                self.config.destination_scope = 'anywhere'
                self.steps(self.ring(self.user), self.forward())
                carrier = self.carrier()
                sid, script = self.incoming(carrier)
                self.assertEqual(self.tags(script), ['dial'])
                change()
                self.config.destination_scope = 'north_america' if name == 'scope narrowed' else 'anywhere'
                self.assertEqual(self.next_fetch(sid), xml())
                self.assertFalse(self.row(sid).forward_legs)
                carrier.stop()
                savepoint.rollback()
                self.env.invalidate_all()

    def test_a_forward_uses_up_the_daily_limit_of_placed_calls(self):
        self.steps(self.forward())
        self.config.calls_per_config_day = 1
        sid, script = self.incoming(self.carrier())
        self.assertEqual(self.rung(script), [FORWARD[1:]])
        self.assertEqual(self.config._calls_today(), 1)
        with self.assertRaises(Exception) as caught:
            self.place()
        self.assertEqual(str(caught.exception), CONFIG_CAP)
        # And a second caller to the same step finds nothing to ring.
        carrier = self.carrier()
        second, script = self.incoming(carrier)
        self.assert_no_row(script, second)

    def test_old_forwards_stop_counting(self):
        self.steps(self.forward())
        sid, _script = self.incoming(self.carrier())
        self.assertEqual(self.config._calls_today(), 1)
        self.row(sid).forwarded_at = self.ago(25 * 3600)
        self.assertEqual(self.config._calls_today(), 0)

    def assert_no_row(self, script, sid):
        self.assertEqual(script, xml())
        self.assertFalse(self.row(sid))

    # Who decides
    def test_only_the_words_for_nobody_took_it_move_the_call_and_the_rest_cost_nothing(self):
        self.steps(self.ring(self.user), self.ring(self.second))
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        for extra in ({'bridge_status': 'SUCCESS'}, {'bridge_status': 'ANSWER'}, {'bridge_status': 'no_answer'},
                      {'bridge_status': 'NO ANSWER!'}, {'exiting': 'true'}, {'bridge_status': 'x' * 40},
                      {'stage': '1'}, {'step': '1'}):
            with self.subTest(extra=extra):
                self.assertEqual(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER, **extra)), xml())
                self.assertEqual(self.row(sid).stage, 0)
        self.assertEqual(len(carrier.sent('GET')), 1)
        self.assertEqual(self.row(sid).rung_user_ids, self.user)

    def test_a_fetch_cannot_name_a_step_or_skip_one(self):
        self.steps(self.ring(self.user), self.ring(self.second), self.ring(self.third))
        sid, _script = self.incoming(self.carrier())
        script = self.next_fetch(sid, bridge_status='NO_ANSWER', stage='2', step='2', route='2')
        self.assertEqual(self.rung(script), [SECOND_PHONE])
        self.assertEqual(self.row(sid).stage, 1)

    def test_changing_a_callflow_leaves_a_call_already_on_it(self):
        first, second, third = self.steps(self.ring(self.user), self.ring(self.second), self.ring(self.third))
        sid, _script = self.incoming(self.carrier())
        self.assertEqual(self.row(sid).route, [first.id, second.id, third.id])
        # Moved in front of where the call stands, it would otherwise ring someone twice or not at all.
        third.sequence = -1
        added = self.env['connect.apidaze.callflow.step'].create(dict(self.forward(), callflow_id=self.flow.id, sequence=-2))
        self.assertEqual(self.rung(self.next_fetch(sid)), [SECOND_PHONE])
        self.assertEqual(self.rung(self.next_fetch(sid)), [THIRD_PHONE])
        self.assertEqual(self.next_fetch(sid), xml())
        self.assertNotIn(added.id, self.row(sid).route)

    def test_a_step_deleted_during_a_call_is_passed_by(self):
        _first, second, _third = self.steps(self.ring(self.user), self.ring(self.second), self.ring(self.third))
        sid, _script = self.incoming(self.carrier())
        second.unlink()
        self.assertEqual(self.rung(self.next_fetch(sid)), [THIRD_PHONE])

    def test_a_row_from_before_callflows_has_one_step(self):
        self.steps(self.ring(self.user), self.ring(self.second))
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        row = self.row(sid)
        self.env.cr.execute('UPDATE connect_apidaze_inbound SET route=NULL, callflow_id=NULL WHERE id=%s', [row.id])
        row.invalidate_recordset()
        self.assertEqual(self.next_fetch(sid), xml())
        self.assertEqual(len(carrier.sent('GET')), 1)

    # Asking the carrier
    def test_a_caller_who_has_gone_rings_nobody_else(self):
        self.steps(self.ring(self.user), self.ring(self.second))
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        answers = {
            'gone': None,
            'ended': {'call_uuid': sid, 'dest': OTHER_CONFIG_NUMBER, 'callstate': 'HANGUP'},
            'another number': {'call_uuid': sid, 'dest': SECOND_ON_LINE[1:], 'callstate': 'ACTIVE'},
            'another call': {'call_uuid': str(uuid4()), 'dest': OTHER_CONFIG_NUMBER, 'callstate': 'ACTIVE'},
        }
        for name, answer in answers.items():
            with self.subTest(name=name), self.env.cr.savepoint() as savepoint:
                with patch.object(carrier, '_get', return_value=answer):
                    self.assertEqual(self.next_fetch(sid), xml())
                self.assertEqual(self.row(sid).stage, 0)
                self.assertEqual(self.row(sid).rung_user_ids, self.user)
                savepoint.rollback()
                self.env.invalidate_all()

    def test_each_try_at_a_step_is_bounded_and_the_next_step_starts_afresh(self):
        self.steps(self.ring(self.user), self.ring(self.second), self.ring(self.third))
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        before = len(carrier.sent('GET'))
        with patch.object(carrier, '_get', return_value=None):
            for _unused in range(STAGE_FETCHES + 4):
                self.assertEqual(self.next_fetch(sid), xml())
        self.assertEqual(len(carrier.sent('GET')) - before, STAGE_FETCHES)
        self.assertEqual(self.row(sid).stage, 0)
        self.assertEqual(self.next_fetch(sid), xml())
        self.row(sid).stage_fetches = 0
        self.assertIn('<dial ', self.next_fetch(sid))
        self.assertEqual(self.row(sid).stage_fetches, 0)

    def test_the_rate_limit_comes_before_the_carrier(self):
        self.steps(self.ring(self.user), self.ring(self.second))
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        before = len(carrier.sent('GET'))
        with patch('odoo.addons.connect_apidaze.models.config.time.time', return_value=1000000 * 60):
            self.env.cr.execute('UPDATE connect_apidaze_config SET script_get_count=%s, script_get_minute=%s '
                                'WHERE id=%s', [120, 1000000, self.config.id])
            self.assertEqual(self.next_fetch(sid), xml())
        self.assertEqual(len(carrier.sent('GET')), before)
        self.assertEqual(self.row(sid).stage, 0)

    def test_a_refetch_for_another_number_or_a_bad_bearer_or_a_closed_call_asks_nothing(self):
        self.steps(self.ring(self.user), self.ring(self.second))
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        before = len(carrier.sent('GET'))
        self.assertEqual(self.fetch(script_fetch(sid, SECOND_ON_LINE[1:], **NO_ANSWER)), xml())
        self.assertEqual(self.intents._callback(self.config.id, 'x' * 43, script_fetch(sid, OTHER_CONFIG_NUMBER, **NO_ANSWER)), xml())
        self.assertEqual(self.fetch(script_fetch(sid, **NO_ANSWER)), xml())
        self.row(sid)._close('gone')
        self.assertEqual(self.next_fetch(sid), xml())
        self.assertEqual(len(carrier.sent('GET')), before)
        self.assertEqual(self.row(sid).stage, 0)

    def test_a_refetch_on_another_application_moves_nothing(self):
        self.steps(self.ring(self.user), self.ring(self.second))
        other_user = new_test_user(self.env, login='flow_other_two', groups='base.group_user,connect.group_user')
        other, _endpoint = build_line(self.env, other_user, bearer='c' * 43, api_key='flow-other-two')
        other._turn_on_dialing()
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        before = len(carrier.sent('GET'))
        self.assertEqual(self.intents._callback(other.id, 'c' * 43, script_fetch(sid, OTHER_CONFIG_NUMBER, **NO_ANSWER)), xml())
        self.assertEqual(len(carrier.sent('GET')), before)
        self.assertEqual(self.row(sid).stage, 0)

    def test_calling_turned_off_or_a_number_gone_stops_the_next_step(self):
        for name, change in {
            'calling': lambda: self.config.write({'dial_enabled': False}),
            'not listed': lambda: self.numbers._apply_listed(self.config, [SECOND_ON_LINE]),
        }.items():
            with self.subTest(name=name), self.env.cr.savepoint() as savepoint:
                self.steps(self.ring(self.user), self.ring(self.second))
                carrier = self.carrier()
                sid, _script = self.incoming(carrier)
                before = len(carrier.sent('GET'))
                change()
                self.assertEqual(self.next_fetch(sid), xml())
                self.assertEqual(len(carrier.sent('GET')), before)
                carrier.stop()
                savepoint.rollback()
                self.env.invalidate_all()

    def test_authority_lost_while_the_carrier_answers_stops_the_next_step(self):
        for name, revoke in {
            'phone': lambda: self.env['connect.apidaze.endpoint'].search([('user_id', '=', self.second.id)]).write({'approved': False}),
            'calling': lambda: self.config.write({'dial_enabled': False}),
            'bearer': lambda: self.config.write({'callback_hash': 'f' * 64, 'script_readback_hash': 'f' * 64}),
            'number': lambda: self.numbers._apply_listed(self.config, [SECOND_ON_LINE]),
            'closed': lambda: self.rows.search([('state', '=', 'open')])._close('gone'),
        }.items():
            with self.subTest(name=name), self.env.cr.savepoint() as savepoint:
                self.steps(self.ring(self.user), self.ring(self.second))
                carrier = self.carrier()
                sid, _script = self.incoming(carrier)
                self.during_get(carrier, revoke)
                self.assertEqual(self.next_fetch(sid), xml())
                self.assertEqual(self.row(sid).rung_user_ids, self.user)
                carrier.stop()
                savepoint.rollback()
                self.env.invalidate_all()

    def test_a_fetch_that_lost_the_race_moves_nothing(self):
        self.steps(self.ring(self.user), self.ring(self.second), self.ring(self.third))
        carrier = self.carrier()
        sid, _script = self.incoming(carrier)
        self.during_get(carrier, lambda: self.row(sid).write({'stage': 1}))
        self.assertEqual(self.next_fetch(sid), xml())
        self.assertEqual(self.row(sid).stage, 1)
        self.assertEqual(self.row(sid).rung_user_ids, self.user)

    def test_the_script_holds_only_its_own_step(self):
        self.steps(self.ring(self.user), self.group(self.second, self.third), self.forward())
        carrier = self.carrier()
        sid, script = self.incoming(carrier)
        for private in (BEARER, sid, INBOUND_CALLER, SECOND_PHONE, THIRD_PHONE, FORWARD[1:], 'http', 'Sales'):
            self.assertNotIn(private, script)
        script = self.next_fetch(sid)
        for private in (BEARER, sid, INBOUND_CALLER, SEAT, FORWARD[1:], 'http', 'Sales'):
            self.assertNotIn(private, script)

    def test_a_leaked_bearer_without_a_live_call_learns_nothing_past_the_first_step(self):
        self.steps(self.ring(self.user), self.ring(self.second))
        carrier = self.carrier()
        script = self.fetch(script_fetch(str(uuid4()), OTHER_CONFIG_NUMBER, **NO_ANSWER))
        self.assertEqual(script, xml())
        # A session the carrier never had is held, and its next fetch reads absent: refused, nobody rung.
        guess = script_fetch(str(uuid4()), OTHER_CONFIG_NUMBER)
        self.assertTrue(self.held(self.fetch(guess)))
        self.assertEqual(self.fetch(guess), xml())
        self.assertEqual(self.rows.search([]).mapped('ending'), ['refused'])
        self.assertFalse(carrier.calls or self.notes)

    def test_a_claimed_ending_is_kept_for_the_step_it_ended(self):
        self.steps(self.ring(self.user), self.ring(self.second))
        sid, _script = self.incoming(self.carrier())
        self.next_fetch(sid)
        self.assertFalse(self.row(sid).untrusted_ending)
        self.next_fetch(sid, bridge_status='SUCCESS')
        self.assertEqual(self.row(sid).untrusted_ending, 'SUCCESS')

    def test_the_watchdog_and_the_look_work_on_a_call_that_moved(self):
        self.steps(self.ring(self.user), self.forward())
        carrier = self.carrier('delete_not_propagating')
        sid, _script = self.incoming(carrier)
        self.next_fetch(sid)
        self.row(sid).deadline = self.ago(1)
        self.rows._cron_look()
        self.assertEqual([request.path for request in carrier.sent('DELETE')], ['calls/' + sid])
        self.row(sid).deadline = self.ago(5000)
        self.intents._cron_watch_calls()
        self.assertEqual((self.row(sid).state, self.row(sid).ending), ('closed', 'unconfirmed'))
