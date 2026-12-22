"""A browser seat rings and answers an incoming call, on the fake carrier.

The park script, the name of the join key and the leg's read are all the fake's. What these tests hold fixed is Connect's side: who is rung, what the
ring and the state say, that a join token is the only authority a browser fetch carries, and how each ending
reads in the history.
"""
from datetime import timedelta
import json
from unittest.mock import patch
from uuid import uuid4
from xml.etree.ElementTree import fromstring

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import new_test_user, tagged

from ..models.inbound import LOOK_SECONDS
from ..tools import wire
from ..tools.client import ProviderError
from ..tools.policy import (
    CONFIRM_RETRY, CONFIRM_SECONDS, DEADLINE_GRACE, JOIN_SECONDS, ROOM_BOUND, WATCHDOG_GRACE, digest, xml)
from .fixtures import (
    BEARER, CALLER, ENDPOINT, INBOUND_CALLER, OTHER_CONFIG_NUMBER, SEAT, browser_seat, build_line,
    make_endpoint, script_fetch)
from .test_callflow import FORWARD
from .test_inbound import InboundCase

RING = 'connect_apidaze_ring'
RING_KEYS = {'call_ref', 'line_key', 'from', 'caller_name', 'partner_id', 'ring_seconds'}
NUMBERS = (INBOUND_CALLER, OTHER_CONFIG_NUMBER, CALLER[1:], ENDPOINT[1:])


class BrowserCase(InboundCase):
    def setUp(self):
        super().setUp()
        self.endpoint.write({'approved': False})
        self.seat = browser_seat(self.config, self.user, CALLER)
        self.rings, self.states = [], []

        def bus_send(user, kind, message, subchannel=None):
            self.rings.append((user.id, kind, message))

        def notify(model, uid, payload):
            self.states.append((uid, dict(payload)))
        for active in (patch.object(type(self.env['res.users']), '_bus_send', bus_send),
                       patch.object(type(self.env['connect.settings']), '_notify_call_state', notify)):
            active.start()
            self.addCleanup(active.stop)

    def person(self, tag):
        user = new_test_user(self.env, login='browser_%s_%s' % (tag, uuid4().hex[:8]),
                             groups='base.group_user,connect.group_user')
        connect_user = self.env['connect.user'].create({'user': user.id})
        self.env['connect.user.tool'].create({
            'user_id': connect_user.id, 'tool_id': self.config.tool_id.id, 'use': 'voice'})
        return user

    def group(self):
        """Ring this person and a second one together, both on browser seats. Returns the second and their seat."""
        second = self.person('second')
        seat = browser_seat(self.config, second, CALLER)
        flow = self.env['connect.apidaze.callflow'].create({'name': 'Browser group', 'config_id': self.config.id})
        self.env['connect.apidaze.callflow.step'].create({
            'callflow_id': flow.id, 'kind': 'group', 'user_ids': [(6, 0, [self.user.id, second.id])]})
        self.number.callflow_id = flow
        return second, seat

    def incoming(self, carrier, called=OTHER_CONFIG_NUMBER, bearer=BEARER, config=None, source='Trunk-VI',
                 confirm=True, **extra):
        """A call comes in. When its script is the park, the carrier holds it in that room and the look confirms it.
        When it is the hold, the carrier fetches again once the hold has reached it."""
        sid = carrier.receive(called)
        params = script_fetch(sid, called, **extra)
        script = self.intents._callback((config or self.config).id, bearer, params)
        parked = self.row(sid)
        if parked.state == 'parked' and parked.room:
            carrier.park(sid, self.room_of(script), source)
            if confirm:
                self.rows._confirm(parked.id)
        elif self.held(script):
            script = self.intents._callback((config or self.config).id, bearer, params)
        return sid, script

    def ring_call(self, carrier=None):
        carrier = carrier or self.carrier()
        sid, script = self.incoming(carrier)
        return carrier, sid, script, self.row(sid)

    def rpc(self, user):
        return self.env['connect.settings'].with_user(user)

    def answer(self, user, row):
        return self.rpc(user).apidaze_answer(row.ring_ref)['join']

    def join(self, carrier, token):
        return self.fetch(carrier.join_fetch(token))

    def rung(self):
        return [(uid, message) for uid, kind, message in self.rings if kind == RING]

    def states_of(self, user):
        return [(payload['state'], payload.get('reason_code')) for uid, payload in self.states if uid == user.id]

    def room_of(self, script):
        return fromstring(script).find('./work/conference').text

    def channel(self, sid):
        return self.env['connect.channel'].search([('sid', '=', sid)])

    def settle(self):
        """Two looks: the first may end the caller's leg, the next finds it gone."""
        self.rows._cron_look()
        self.rows._cron_look()

    def deletes(self, carrier):
        return [request.path for request in carrier.sent('DELETE')]


@tagged('post_install', '-at_install')
class TestBrowserRing(BrowserCase):
    def test_incoming_call_parks_caller_and_rings_browser_seat(self):
        """A call to a number held by a browser seat parks the caller and rings that person in the browser."""
        carrier, sid, script, row = self.ring_call()
        work = fromstring(script).find('work')
        self.assertEqual([child.tag for child in work], ['ringback', 'conference', 'hangup'])
        self.assertNotIn('<dial', script)
        self.assertRegex(row.room, r'[0-9a-f]{32}')
        self.assertEqual(work.find('conference').text, row.room)
        self.assertEqual((row.user_id, row.endpoint_id, row.state), (self.user, self.seat, 'open'))
        self.assertEqual(row.rung_user_ids, self.user)
        self.assertTrue(row.ring_ref)
        now = fields.Datetime.now()
        self.assertGreater(row.ring_ends, now)
        self.assertLessEqual(row.ring_ends, now + timedelta(seconds=self.config.ring_limit + 2))
        self.assertEqual([(request.method, request.path) for request in carrier.sent('GET')], [('GET', 'calls/' + sid)])
        self.assertFalse(carrier.sent('POST') or carrier.sent('DELETE'))
        for private in (BEARER, sid, row.ring_ref, INBOUND_CALLER, SEAT, 'http'):
            self.assertNotIn(private, script)
        ((uid, message),) = self.rung()
        self.assertEqual(uid, self.user.id)
        self.assertEqual(set(message), RING_KEYS)
        self.assertEqual(message['call_ref'], row.ring_ref)
        self.assertEqual(message['from'], '+' + INBOUND_CALLER)
        self.assertEqual(message['line_key'], self.config._line_key())
        self.assertEqual(message['ring_seconds'], self.config.ring_limit)
        self.assertNotIn(row.room, json.dumps(message))

    def test_ring_reaches_only_the_persons_private_channel(self):
        """Only the person on the seat is rung, and what travels on the shared state channel holds no number."""
        bystander = self.person('bystander')
        carrier, sid, script, row = self.ring_call()
        self.assertEqual([uid for uid, _message in self.rung()], [self.user.id])
        with self.assertRaises(UserError):
            self.rpc(bystander).apidaze_answer(row.ring_ref)
        self.assertFalse(self.row(sid).join_ids)
        token = self.answer(self.user, row)
        self.join(carrier, token)
        self.rpc(self.user).apidaze_hang_up(row.ring_ref)
        self.settle()
        self.assertTrue(self.states)
        self.assertEqual(self.states_of(bystander), [])
        said = json.dumps(self.states)
        for number in NUMBERS:
            self.assertNotIn(number, said)
        self.assertNotIn(row.room, said)

    def test_ring_names_caller_partner(self):
        """The ring carries the caller's name and partner, and says so plainly when nobody matches."""
        carrier, sid, _script, row = self.ring_call()
        self.assertEqual(self.rung()[0][1]['partner_id'], False)
        self.assertEqual(self.rung()[0][1]['caller_name'], '')
        partner = self.env['res.partner'].create({'name': 'Caller %s' % uuid4().hex[:6], 'phone': '+' + INBOUND_CALLER})
        self.assertEqual(self.env['res.partner'].get_partner_by_number('+' + INBOUND_CALLER), partner)
        self.rings.clear()
        _sid, _script = self.incoming(carrier)
        ((_uid, message),) = self.rung()
        self.assertEqual((message['partner_id'], message['caller_name']), (partner.id, partner.name))

    def test_a_browser_seat_that_is_not_approved_passes_the_step_and_never_hangs_up_a_caller(self):
        """An unapproved browser seat is not rung and nobody is parked: the next person's SIP phone rings."""
        sip_user = self.person('sip')
        sip = make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': sip_user.id, 'endpoint_type': 'sipaccount',
            'identity': 'dark5082@sip.connect.invalid', 'caller_id': CALLER, 'approved': True})
        self.number.write({'user_ids': [(6, 0, [self.user.id, sip_user.id])]})
        self.seat.write({'approved': False})
        carrier = self.carrier()
        sid, script = self.incoming(carrier)
        self.assertEqual([(child.tag, child.text) for child in fromstring(script).find('./work/dial')],
                         [('sipaccount', sip.identity)])
        self.assertNotIn('<conference', script)
        row = self.row(sid)
        self.assertFalse(row.ring_ref or row.room or row.ring_ends)
        self.assertEqual(self.rung(), [])

    def test_a_browser_seat_that_is_not_approved_alone_rings_nobody(self):
        """With no other seat the call has nobody to ring, and no browser is told the room or rung."""
        carrier = self.carrier()
        self.seat.write({'approved': False})
        self.assertIsNone(self.number._inbound_target())
        sid, script = self.incoming(carrier)
        self.assertEqual(script, xml())
        row = self.row(sid)
        self.assertFalse(row.ring_ref or row.room or row.ring_ends)
        self.assertEqual(self.rung(), [])

    def test_refetch_while_ringing_browser_hangs_up(self):
        """A second fetch for a call already ringing a browser gets the hangup and rings nobody again."""
        carrier, sid, _script, row = self.ring_call()
        for _unused in range(3):
            self.assertEqual(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER)), xml())
        self.assertEqual(len(carrier.sent('GET')), 1)
        self.assertEqual(len(self.rung()), 1)
        self.assertEqual(self.row(sid).ring_ref, row.ring_ref)
        self.assertFalse(carrier.sent('DELETE'))

    def test_a_step_for_a_browser_seat_can_ring(self):
        """A callflow step shows a browser seat as able to ring, and says what is missing when it is not."""
        flow = self.env['connect.apidaze.callflow'].create({'name': 'Solo', 'config_id': self.config.id})
        step = self.env['connect.apidaze.callflow.step'].create({
            'callflow_id': flow.id, 'kind': 'person', 'user_id': self.user.id})
        self.assertFalse(step.trouble)
        self.seat.write({'approved': False})
        step.invalidate_recordset()
        self.assertIn('browser', step.trouble)

    def test_mixed_stage_rings_only_the_path_taken(self):
        """A step with a SIP phone and a browser seat dials the phone, and records and tells only that person."""
        sip_user = self.person('sip')
        sip = make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': sip_user.id, 'endpoint_type': 'sipaccount',
            'identity': 'mixed5082@sip.connect.invalid', 'caller_id': CALLER, 'approved': True})
        flow = self.env['connect.apidaze.callflow'].create({'name': 'Mixed', 'config_id': self.config.id})
        self.env['connect.apidaze.callflow.step'].create({
            'callflow_id': flow.id, 'kind': 'group', 'user_ids': [(6, 0, [self.user.id, sip_user.id])]})
        self.number.callflow_id = flow
        carrier, sid, script, row = self.ring_call()
        self.assertEqual([(child.tag, child.text) for child in fromstring(script).find('./work/dial')],
                         [('sipaccount', sip.identity)])
        self.assertNotIn('<conference', script)
        self.assertEqual((row.rung_user_ids, row.user_id, row.endpoint_id), (sip_user, sip_user, sip))
        self.assertFalse(row.ring_ref or row.room)
        self.assertFalse(self.rung())
        told = [uid for uid, kind, _message in self.rings if kind == 'simple_notification']
        self.assertEqual(told, [sip_user.id])


@tagged('post_install', '-at_install')
class TestBrowserJoin(BrowserCase):
    def test_answer_mints_join_and_fetch_joins_same_conference(self):
        """Accepting mints one short token, and the browser's fetch with it joins the caller's conference."""
        carrier, sid, script, row = self.ring_call()
        reads = len(carrier.sent('GET'))
        result = self.rpc(self.user).apidaze_answer(row.ring_ref)
        self.assertEqual(set(result), {'join'})
        token = result['join']
        join = self.row(sid).join_ids
        self.assertEqual((len(join), join.user_id, join.config_id, join.inbound_id), (1, self.user, self.config, row))
        self.assertFalse(join.consumed_at)
        self.assertLessEqual((join.expires - fields.Datetime.now()).total_seconds(), JOIN_SECONDS)
        joined = self.join(carrier, token)
        self.assertEqual(self.room_of(joined), self.room_of(script))
        self.assertEqual([child.tag for child in fromstring(joined).find('work')], ['conference', 'hangup'])
        row = self.row(sid)
        self.assertEqual((row.answered_user_id, row.user_id, row.endpoint_id), (self.user, self.user, self.seat))
        self.assertTrue(row.answered_at and join.consumed_at)
        self.assertEqual(len(carrier.sent('GET')), reads, 'A join asks the carrier nothing.')
        self.assertFalse(carrier.sent('DELETE'))
        self.assertIn(('in_call', 'answered'), self.states_of(self.user))
        for private in (token, BEARER, sid, row.ring_ref):
            self.assertNotIn(private, joined)

    def test_join_token_is_hashed_at_rest(self):
        """The database holds the token's digest and the token itself nowhere."""
        carrier, sid, _script, row = self.ring_call()
        token = self.answer(self.user, row)
        self.join(carrier, token)
        join = self.row(sid).join_ids
        self.assertEqual(join.token_hash, digest(token))
        self.env.flush_all()
        self.env.cr.execute("""SELECT row_to_json(j)::text FROM connect_apidaze_join j
                               UNION ALL SELECT row_to_json(i)::text FROM connect_apidaze_inbound i""")
        stored = ' '.join(found[0] for found in self.env.cr.fetchall())
        self.assertIn(digest(token), stored)
        self.assertNotIn(token, stored)

    def test_join_token_single_use(self):
        """A token joins once. Using it again hangs up and changes nothing."""
        carrier, sid, _script, row = self.ring_call()
        token = self.answer(self.user, row)
        self.assertEqual([child.tag for child in fromstring(self.join(carrier, token)).find('work')],
                         ['conference', 'hangup'])
        answered_at = self.row(sid).answered_at
        self.assertEqual(self.join(carrier, token), xml())
        self.assertEqual((self.row(sid).answered_user_id, self.row(sid).answered_at), (self.user, answered_at))

    def test_join_token_expired_refused(self):
        """A token past its few seconds hangs up, and nobody is marked answered."""
        carrier, sid, _script, row = self.ring_call()
        token = self.answer(self.user, row)
        self.row(sid).join_ids.sudo().expires = self.ago(1)
        self.env.flush_all()
        self.assertEqual(self.join(carrier, token), xml())
        self.assertFalse(self.row(sid).answered_user_id)
        self.assertFalse(self.row(sid).join_ids.consumed_at)

    def test_join_token_other_plan_refused(self):
        """A token is good on its own plan only, and a refusal elsewhere does not spend it."""
        carrier, sid, _script, row = self.ring_call()
        token = self.answer(self.user, row)
        owner = new_test_user(self.env, login='browser_owner_%s' % uuid4().hex[:8],
                              groups='base.group_user,connect.group_user')
        other, _seat = build_line(self.env, owner, bearer='c' * 43, api_key='synthetic-other')
        params = carrier.join_fetch(token)
        self.assertEqual(self.intents._callback(other.id, 'c' * 43, params), xml())
        self.assertEqual(self.intents._callback(other.id, BEARER, params), xml())
        self.assertEqual(self.intents._callback(self.config.id, 'c' * 43, params), xml())
        self.assertFalse(self.row(sid).answered_user_id)
        self.assertFalse(self.row(sid).join_ids.consumed_at)
        self.assertEqual([child.tag for child in fromstring(self.fetch(params)).find('work')], ['conference', 'hangup'])

    def test_join_unknown_or_missing_token_refused(self):
        """A fetch that carries the join key and no good token hangs up and never falls through to a dial."""
        carrier, sid, _script, row = self.ring_call()
        stranger = carrier.receive(OTHER_CONFIG_NUMBER)
        reads = len(carrier.sent('GET'))
        cases = (
            {'session_id': str(uuid4()), wire.JOIN: 'x' * 43},
            {'session_id': str(uuid4()), wire.JOIN: ''},
            {'session_id': str(uuid4()), wire.JOIN: 7},
            {'session_id': str(uuid4()), wire.JOIN: 'x' * 600},
            script_fetch(stranger, OTHER_CONFIG_NUMBER, **{wire.JOIN: 'x' * 43}),
            script_fetch(stranger, OTHER_CONFIG_NUMBER, **{wire.JOIN: ''}),
        )
        for params in cases:
            with self.subTest(params=sorted(params)):
                self.assertEqual(self.fetch(params), xml())
        self.assertFalse(self.row(stranger))
        self.assertEqual(self.rows.search_count([]), 1)
        self.assertEqual(len(carrier.sent('GET')), reads)
        self.assertFalse(carrier.sent('DELETE'))
        self.assertFalse(self.row(sid).answered_user_id)

    def test_forged_user_keys_fetches_hang_up_and_write_nothing(self):
        """Anyone holding the key can make a fetch carry any parameters. Only a live token gets anything."""
        carrier, sid, _script, row = self.ring_call()
        token = self.answer(self.user, row)
        before = (self.rows.search_count([]), self.env['connect.apidaze.join'].search_count([]),
                  self.intents.search_count([]), len(carrier.sent('GET')), len(self.rung()))
        forged = (
            script_fetch(str(uuid4()), 'n' * 43),
            script_fetch(sid, 'n' * 43, exiting='true'),
            script_fetch(sid, OTHER_CONFIG_NUMBER, exiting='true', **{wire.JOIN: 'y' * 43}),
            {'session_id': sid, 'exiting': 'true', wire.JOIN: 'y' * 43},
            {'session_id': str(uuid4()), 'destination_number': OTHER_CONFIG_NUMBER, wire.JOIN: token[::-1]},
        )
        for params in forged:
            with self.subTest(params=sorted(params)):
                self.assertEqual(self.fetch(params), xml())
        after = (self.rows.search_count([]), self.env['connect.apidaze.join'].search_count([]),
                 self.intents.search_count([]), len(carrier.sent('GET')), len(self.rung()))
        self.assertEqual(before, after)
        self.assertFalse(carrier.sent('DELETE'))
        self.assertFalse(self.row(sid).untrusted_ending)
        self.assertFalse(self.row(sid).answered_user_id)
        self.assertEqual([child.tag for child in fromstring(self.join(carrier, token)).find('work')],
                         ['conference', 'hangup'])

    def test_a_join_after_the_ring_ends_is_refused(self):
        """A pass spent once the ring is over joins nobody, and the caller's leg is ended and not joined."""
        carrier, sid, _script, row = self.ring_call()
        token = self.answer(self.user, row)
        self.row(sid).ring_ends = self.ago(1)
        self.env.flush_all()
        self.assertEqual(self.join(carrier, token), xml())
        self.assertFalse(self.row(sid).answered_user_id)
        self.rows._cron_look()
        self.assertEqual(self.deletes(carrier), ['calls/' + sid])
        self.assertEqual(self.join(carrier, token), xml())
        self.assertFalse(self.row(sid).answered_user_id)

    def test_accepting_at_the_end_of_the_ring_keeps_the_caller(self):
        """Accept extends the ring to the pass's life, so a look at the old end ends nobody and the join lands."""
        carrier, sid, _script, row = self.ring_call()
        self.row(sid).ring_ends = fields.Datetime.now() + timedelta(seconds=1)
        self.env.flush_all()
        token = self.answer(self.user, row)
        extended = self.row(sid).ring_ends
        self.assertGreaterEqual((extended - fields.Datetime.now()).total_seconds(), JOIN_SECONDS - 2)
        self.assertGreaterEqual(extended, self.row(sid).join_ids.expires)
        self.rows._cron_look()
        self.assertFalse(carrier.sent('DELETE'))
        self.assertEqual([child.tag for child in fromstring(self.join(carrier, token)).find('work')],
                         ['conference', 'hangup'])
        self.assertEqual(self.row(sid).answered_user_id, self.user)

    def test_a_join_spends_no_script_budget(self):
        """A join never counts against the per-minute cap that real incoming calls need."""
        carrier, sid, _script, row = self.ring_call()
        token = self.answer(self.user, row)
        self.env.flush_all()
        self.env.cr.execute('SELECT script_get_count FROM connect_apidaze_config WHERE id=%s', [self.config.id])
        before = self.env.cr.fetchone()[0]
        for params in (carrier.join_fetch('z' * 43), carrier.join_fetch(token)):
            self.fetch(params)
        self.env.cr.execute('SELECT script_get_count FROM connect_apidaze_config WHERE id=%s', [self.config.id])
        self.assertEqual(self.env.cr.fetchone()[0], before)

    def test_answer_by_person_not_rung_refused(self):
        """Only someone the call is ringing can answer, decline or hang it up."""
        stranger = self.person('stranger')
        carrier, sid, _script, row = self.ring_call()
        for call in ('apidaze_answer', 'apidaze_decline', 'apidaze_hang_up'):
            for ref in (row.ring_ref, 'u' * 43, '', None):
                with self.subTest(call=call, ref=ref), self.assertRaises(UserError):
                    getattr(self.rpc(stranger), call)(ref)
        self.assertTrue(self.rpc(self.user).apidaze_hang_up(row.ring_ref), 'Ending a ring one is on changes nothing.')
        self.assertFalse(self.row(sid).join_ids)
        self.assertFalse(self.row(sid).declined_user_ids)
        self.assertFalse(carrier.sent('DELETE'))
        self.assertEqual(self.states_of(stranger), [])

    def test_join_after_seat_revoked_refused(self):
        """A seat taken away between accepting and joining joins nobody."""
        carrier, sid, _script, row = self.ring_call()
        token = self.answer(self.user, row)
        self.seat.write({'approved': False})
        self.assertEqual(self.join(carrier, token), xml())
        self.assertFalse(self.row(sid).answered_user_id)
        self.assertEqual(self.row(sid).state, 'open')

    def test_second_answer_hangs_up_and_cancels_other_rings(self):
        """When two people accept, the first join wins, the other hangs up, and the other rings are cancelled."""
        second, _seat = self.group()
        carrier, sid, _script, row = self.ring_call()
        self.assertEqual(row.rung_user_ids, self.user | second)
        self.assertCountEqual([uid for uid, _message in self.rung()], [self.user.id, second.id])
        first_token, second_token = self.answer(self.user, row), self.answer(second, row)
        self.assertEqual([child.tag for child in fromstring(self.join(carrier, first_token)).find('work')],
                         ['conference', 'hangup'])
        self.assertEqual(self.join(carrier, second_token), xml())
        row = self.row(sid)
        self.assertEqual(row.answered_user_id, self.user)
        self.assertIn(('in_call', 'answered'), self.states_of(second), 'Their ring is cancelled by this state.')
        self.assertFalse(carrier.sent('DELETE'), 'The caller is still on the call with the first person.')
        with self.assertRaises(UserError):
            self.answer(second, row)

    def test_answering_moves_the_deadline_to_the_talk_limit(self):
        """A call answered late in the ring is not cut a minute after, and one answered is bounded by the talk limit."""
        carrier, sid, _script, row = self.ring_call()
        self.join(carrier, self.answer(self.user, row))
        row = self.row(sid)
        talk = self.config._talk_seconds()
        self.assertAlmostEqual((row.deadline - row.answered_at).total_seconds(), talk + DEADLINE_GRACE, delta=2)


@tagged('post_install', '-at_install')
class TestBrowserEndings(BrowserCase):
    def test_decline_by_everyone_ends_caller_and_records_missed(self):
        """When every person declines, the caller's leg ends and the history reads no answer."""
        second, _seat = self.group()
        carrier, sid, _script, row = self.ring_call()
        self.assertTrue(self.rpc(self.user).apidaze_decline(row.ring_ref))
        self.assertIn(('ended', 'declined'), self.states_of(self.user))
        self.assertEqual(self.states_of(second), [])
        self.assertEqual((self.row(sid).declined_user_ids, self.row(sid).state), (self.user, 'open'))
        self.assertFalse(carrier.sent('DELETE'))
        self.assertTrue(self.rpc(second).apidaze_decline(row.ring_ref))
        self.assertLessEqual(self.row(sid).ring_ends, fields.Datetime.now())
        self.settle()
        self.assertEqual(self.deletes(carrier), ['calls/' + sid])
        row = self.row(sid)
        self.assertEqual((row.state, row.ending, row.ledger_done), ('closed', 'gone', True))
        self.assertIn(('ended', 'declined'), self.states_of(second))
        call = self.channel(sid).call
        self.assertEqual((call.status, call.duration), ('no-answer', 0))
        self.assertFalse(call.answered_user)
        self.assertEqual(call.called_users, self.user | second)

    def test_a_later_browser_ring_is_only_for_the_people_its_step_rings(self):
        """Someone an earlier step rang stays in the history but is not rung by a later browser step: they can neither
        accept nor decline it, so everyone that step rings declining moves the call on."""
        earlier = self.person('earlier')
        make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': earlier.id, 'endpoint_type': 'sipaccount',
            'identity': 'earlier5083@sip.connect.invalid', 'caller_id': CALLER, 'approved': True})
        flow = self.env['connect.apidaze.callflow'].create({'name': 'Desk then browser', 'config_id': self.config.id})
        steps = self.env['connect.apidaze.callflow.step']
        for sequence, values in enumerate(({'kind': 'person', 'user_id': earlier.id},
                                           {'kind': 'person', 'user_id': self.user.id},
                                           {'kind': 'forward', 'forward_to': FORWARD})):
            steps.create(dict(values, callflow_id=flow.id, sequence=sequence))
        self.number.callflow_id = flow
        carrier, sid, script, _row = self.ring_call()
        self.assertIn('<sipaccount>', script)
        self.assertIn('<conference', self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER, bridge_status='NO_ANSWER')))
        row = self.row(sid)
        self.assertEqual((row.stage, row.rung_user_ids, row.ringing_user_ids), (1, earlier | self.user, self.user))
        self.assertEqual([uid for uid, _message in self.rung()], [self.user.id])
        for refused in (self.rpc(earlier).apidaze_decline, self.rpc(earlier).apidaze_answer):
            with self.assertRaises(UserError):
                refused(row.ring_ref)
        self.rpc(self.user).apidaze_decline(row.ring_ref)
        self.assertTrue(self.row(sid)._unanswered_past_ring())
        self.assertEqual(self.states_of(earlier), [])

    def test_ring_timeout_ends_caller_and_records_missed(self):
        """A ring nobody answers ends the caller's leg and reads no answer with no duration."""
        carrier, sid, _script, row = self.ring_call()
        self.row(sid).ring_ends = self.ago(1)
        self.rows._cron_look()
        self.assertEqual(self.deletes(carrier), ['calls/' + sid])
        self.assertIn(('ended', 'no_answer'), self.states_of(self.user))
        with self.assertRaises(UserError):
            self.answer(self.user, row)
        self.rows._cron_look()
        row = self.row(sid)
        self.assertEqual((row.state, row.ending), ('closed', 'gone'))
        call = self.channel(sid).call
        self.assertEqual((call.status, call.duration), ('no-answer', 0))
        self.assertFalse(call.answered_user)
        self.assertEqual(call.called_users, self.user)

    def test_caller_hang_up_cancels_ring_and_refuses_join(self):
        """A caller who leaves stops the ring, and a token already minted joins nobody."""
        carrier, sid, _script, row = self.ring_call()
        token = self.answer(self.user, row)
        carrier.hang_up(sid)
        self.rows._cron_look()
        row = self.row(sid)
        self.assertEqual((row.state, row.ending), ('closed', 'gone'))
        self.assertIn(('ended', 'caller_left'), self.states_of(self.user))
        self.assertEqual(self.join(carrier, token), xml())
        self.assertFalse(self.row(sid).answered_user_id)
        with self.assertRaises(UserError):
            self.answer(self.user, row)
        self.assertFalse(carrier.sent('DELETE'))

    def test_browser_hang_up_ends_caller_leg(self):
        """The person who answered ends the call, and only the caller's verified leg is ever ended."""
        carrier, sid, _script, row = self.ring_call()
        token = self.answer(self.user, row)
        params = carrier.join_fetch(token)
        self.fetch(params)
        other = self.person('other')
        with self.assertRaises(UserError):
            self.rpc(other).apidaze_hang_up(row.ring_ref)
        self.assertFalse(carrier.sent('DELETE'))
        self.assertTrue(self.rpc(self.user).apidaze_hang_up(row.ring_ref))
        self.assertEqual(self.deletes(carrier), ['calls/' + sid])
        self.assertIn(params['session_id'], carrier.calls, 'A leg nobody verified is never ended.')
        self.rows._cron_look()
        self.assertIn(('ended', 'hung_up'), self.states_of(self.user))
        self.assertEqual(self.row(sid).state, 'closed')

    def test_ending_before_the_join_withdraws_the_pass(self):
        """A person who ends the call after accepting and before the join leaves nothing a late fetch can spend."""
        carrier, sid, _script, row = self.ring_call()
        token = self.answer(self.user, row)
        self.assertTrue(self.rpc(self.user).apidaze_hang_up(row.ring_ref))
        self.assertFalse(self.row(sid).join_ids)
        self.assertEqual(self.join(carrier, token), xml())
        self.assertFalse(self.row(sid).answered_user_id)
        self.assertFalse(carrier.sent('DELETE'))

    def test_a_browser_leg_that_left_ends_the_caller(self):
        """When the answering browser's leg was seen and is gone, the caller's leg is ended with it."""
        carrier, sid, _script, row = self.ring_call()
        params = carrier.join_fetch(self.answer(self.user, row))
        self.fetch(params)
        leg = params['session_id']
        self.rows._cron_look()
        self.assertTrue(self.row(sid).join_ids.leg_seen)
        self.assertFalse(carrier.sent('DELETE'))
        carrier.hang_up(leg)
        self.rows._cron_look()
        self.assertEqual(self.deletes(carrier), ['calls/' + sid])
        self.settle()
        self.assertIn(('ended', 'hung_up'), self.states_of(self.user))

    def test_a_browser_leg_never_found_is_not_taken_for_one_that_left(self):
        """A carrier that does not list a WebRTC leg must not end every answered call."""
        carrier, sid, _script, row = self.ring_call()
        params = carrier.join_fetch(self.answer(self.user, row))
        self.fetch(params)
        carrier.hang_up(params['session_id'])
        self.rows._cron_look()
        self.rows._cron_look()
        self.assertFalse(self.row(sid).join_ids.leg_seen)
        self.assertFalse(carrier.sent('DELETE'))
        self.assertEqual(self.row(sid).state, 'open')

    def test_answered_call_history_names_answerer_and_partner(self):
        """In a group the person who answered is the answerer, and the duration counts from the answer."""
        partner = self.env['res.partner'].create({'name': 'Caller %s' % uuid4().hex[:6], 'phone': '+' + INBOUND_CALLER})
        second, second_seat = self.group()
        carrier, sid, _script, row = self.ring_call()
        self.join(carrier, self.answer(second, row))
        row = self.row(sid)
        self.assertEqual((row.user_id, row.endpoint_id, row.answered_user_id), (second, second_seat, second))
        row.sudo().answered_at = self.ago(40)
        self.rpc(second).apidaze_hang_up(row.ring_ref)
        self.rows._cron_look()
        channel = self.channel(sid)
        call = channel.call
        self.assertEqual((call.status, call.answered_user, call.partner), ('completed', second, partner))
        self.assertEqual(call.called_users, self.user | second)
        self.assertEqual((channel.called_pbx_user, channel.called_user), (second.connect_user, second))
        self.assertGreaterEqual(call.duration, 35)
        self.assertLessEqual(call.duration, 120)


@tagged('post_install', '-at_install')
class TestBrowserLook(BrowserCase):
    def test_the_panel_look_asks_the_carrier_no_more_than_every_few_seconds(self):
        """A panel that asks again at once gets the same answer without another read of the carrier."""
        carrier, sid, _script, row = self.ring_call()
        look = self.rpc(self.user).apidaze_look
        reads = len(carrier.sent('GET'))
        self.assertEqual(look(row.ring_ref), {'state': 'ringing', 'reason_code': ''})
        one_look = len(carrier.sent('GET')) - reads
        self.assertGreater(one_look, 0)
        self.assertEqual(look(row.ring_ref), {'state': 'ringing', 'reason_code': ''})
        self.assertEqual(len(carrier.sent('GET')), reads + one_look)
        self.row(sid).looked_at = self.ago(LOOK_SECONDS + 1)
        self.env.flush_all()
        look(row.ring_ref)
        self.assertEqual(len(carrier.sent('GET')), reads + 2 * one_look)

    def test_the_panel_look_is_for_people_who_are_rung(self):
        """Anyone else is told only that the call is no longer ringing for them, and the carrier is not read."""
        carrier, sid, _script, row = self.ring_call()
        reads = len(carrier.sent('GET'))
        with self.assertRaises(UserError):
            self.rpc(self.person('bystander')).apidaze_look(row.ring_ref)
        with self.assertRaises(UserError):
            self.rpc(self.user).apidaze_look('x' * 43)
        self.assertEqual(len(carrier.sent('GET')), reads)

    def test_the_panel_look_says_how_a_ring_ended(self):
        """A caller who left, and then an answered call, read as the panel needs them."""
        carrier, sid, _script, row = self.ring_call()
        carrier.hang_up(sid)
        self.assertEqual(self.rpc(self.user).apidaze_look(row.ring_ref), {'state': 'ended', 'reason_code': 'caller_left'})

    def test_the_panel_look_says_in_call_once_joined(self):
        carrier, sid, _script, row = self.ring_call()
        self.join(carrier, self.answer(self.user, row))
        self.assertEqual(self.rpc(self.user).apidaze_look(row.ring_ref), {'state': 'in_call', 'reason_code': 'answered'})


@tagged('post_install', '-at_install')
class TestSipSeatUnchanged(InboundCase):
    def test_sip_seat_incoming_dial_unchanged(self):
        """A person on a SIP phone is still rung by a dial, with no park, no ring message and no join."""
        sent = []

        def bus_send(user, kind, message, subchannel=None):
            sent.append(kind)
        with patch.object(type(self.env['res.users']), '_bus_send', bus_send):
            carrier = self.carrier()
            sid, script = self.incoming(carrier)
        work = fromstring(script).find('work')
        self.assertEqual([child.tag for child in work], ['dial', 'hangup'])
        self.assertEqual([(child.tag, child.text) for child in work.find('dial')], [('sipaccount', SEAT)])
        self.assertNotIn('<conference', script)
        row = self.row(sid)
        self.assertEqual((row.endpoint_id, row.user_id), (self.endpoint, self.user))
        self.assertFalse(row.ring_ref or row.room or row.join_ids)
        self.assertNotIn(RING, sent)
        with self.assertRaises(UserError):
            self.env['connect.settings'].with_user(self.user).apidaze_answer('u' * 43)


@tagged('post_install', '-at_install')
class TestBrowserConfirm(BrowserCase):
    """The first fetch parks the caller before the carrier is asked anything; the look rings only a confirmed call."""

    def parked(self, carrier, **extra):
        sid, script = self.incoming(carrier, confirm=False, **extra)
        return sid, script, self.row(sid)

    def late(self, row):
        row.sudo().write({'deadline': fields.Datetime.now() - timedelta(seconds=1)})

    def assert_refused_quietly(self, carrier, sid):
        row = self.row(sid)
        self.assertEqual((row.state, row.ending, row.ledger_done), ('closed', 'refused', True))
        self.assertFalse(row.ring_ref or row.rung_user_ids)
        self.assertFalse(self.rung())
        self.assertFalse(self.channel(sid))

    def test_the_first_fetch_parks_before_asking_the_carrier_and_rings_nobody(self):
        """The park is answered with no GET and no dial, and the row waits for the carrier with nobody rung."""
        carrier = self.carrier()
        sid, script, row = self.parked(carrier)
        self.assertEqual([child.tag for child in fromstring(script).find('work')], ['ringback', 'conference', 'hangup'])
        self.assertEqual(self.room_of(script), row.room)
        self.assertEqual(row.state, 'parked')
        self.assertFalse(carrier.sent('GET') or carrier.sent('POST') or carrier.sent('DELETE'))
        self.assertFalse(row.ring_ref or row.rung_user_ids or row.caller)
        self.assertFalse(self.rung())
        self.assertFalse(self.channel(sid))

    def test_a_confirmed_call_rings_in_the_room_it_was_parked_in(self):
        """The read that confirms the call keeps the room the caller already waits in, and names the caller."""
        carrier = self.carrier()
        sid, script, row = self.parked(carrier)
        self.rows._confirm(row.id)
        row = self.row(sid)
        self.assertEqual((row.state, row.room), ('open', self.room_of(script)))
        self.assertEqual(row.caller, '+' + INBOUND_CALLER)
        self.assertEqual([(request.method, request.path) for request in carrier.sent('GET')], [('GET', 'calls/' + sid)])
        self.assertEqual(len(self.rung()), 1)
        self.assertTrue(self.channel(sid))

    def test_a_browser_call_claiming_our_number_is_ended_and_rings_nobody(self):
        """Anyone with the browser key can make the carrier fetch naming our number. Its read is not from a trunk."""
        carrier = self.carrier()
        sid, _script, row = self.parked(carrier, source='RTC')
        self.assertFalse(self.rows._confirm(row.id))
        self.assertEqual(self.row(sid).state, 'parked')
        self.assertFalse(carrier.sent('DELETE'))
        self.late(row)
        self.assertTrue(self.rows._confirm(row.id))
        self.assertEqual(self.deletes(carrier), ['calls/' + sid])
        self.assert_refused_quietly(carrier, sid)

    def test_a_read_before_the_script_lands_waits_and_a_late_one_gives_up_without_ending_anything(self):
        """Absent before the park reached the carrier is asked again; past the window the row closes, ending nothing."""
        carrier = self.carrier()
        sid, _script, row = self.parked(carrier)
        carrier.wait_for_script(sid)
        self.rows._confirm(row.id)
        self.assertEqual(self.row(sid).state, 'parked')
        self.assertFalse(self.rung())
        self.late(row)
        self.rows._confirm(row.id)
        self.assertFalse(carrier.sent('DELETE'))
        self.assert_refused_quietly(carrier, sid)

    def test_a_call_in_another_room_is_never_ended(self):
        """A read that does not hold this row's room is not the call Connect parked, so nothing is deleted."""
        carrier = self.carrier()
        sid, _script, row = self.parked(carrier)
        carrier.park(sid, 'f' * 32)
        self.late(row)
        self.rows._confirm(row.id)
        self.assertFalse(carrier.sent('DELETE'))
        self.assert_refused_quietly(carrier, sid)

    def test_a_seat_switched_off_while_parked_ends_the_caller(self):
        """Authority is read again at confirmation: with no browser seat left, the parked caller is ended."""
        carrier = self.carrier()
        sid, _script, row = self.parked(carrier)
        self.seat.write({'approved': False})
        self.rows._confirm(row.id)
        self.assertEqual(self.deletes(carrier), ['calls/' + sid])
        self.assert_refused_quietly(carrier, sid)

    def test_a_second_fetch_for_a_parked_call_hangs_up_and_parks_nothing_more(self):
        carrier = self.carrier()
        sid, _script, row = self.parked(carrier)
        self.assertEqual(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER)), xml())
        self.assertEqual(self.rows.search_count([('sid', '=', sid)]), 1)
        self.assertEqual(self.row(sid).state, 'parked')
        self.assertFalse(carrier.sent('GET'))

    def test_the_watchdog_closes_a_parked_call_without_history(self):
        carrier = self.carrier()
        sid, _script, row = self.parked(carrier)
        row.sudo().write({'deadline': fields.Datetime.now() - timedelta(seconds=WATCHDOG_GRACE + 1)})
        self.rows._cron_watch()
        self.assert_refused_quietly(carrier, sid)

    def test_a_read_that_passes_late_still_rings(self):
        """The window bounds the waiting, never a call the carrier has confirmed."""
        carrier = self.carrier()
        sid, _script, row = self.parked(carrier)
        self.late(row)
        self.assertTrue(self.rows._confirm(row.id))
        self.assertEqual(self.row(sid).state, 'open')
        self.assertEqual(len(self.rung()), 1)
        self.assertFalse(carrier.sent('DELETE'))

    def test_the_look_waits_for_a_script_that_lands_after_its_first_read(self):
        """The park's trigger runs the look before the carrier has the script. The look reads again, and rings."""
        carrier = self.carrier()
        sid, script, row = self.parked(carrier)
        carrier.wait_for_script(sid)
        naps = []

        def nap(seconds):
            naps.append(seconds)
            carrier.park(sid, self.room_of(script))
        with patch('odoo.addons.connect_apidaze.models.inbound.time.sleep', nap):
            self.rows._cron_look()
        self.assertEqual(naps, [CONFIRM_RETRY])
        self.assertEqual(self.row(sid).state, 'open')
        self.assertEqual([request.path for request in carrier.sent('GET')][:2], ['calls/' + sid] * 2)
        self.assertEqual(len(self.rung()), 1)

    def test_the_look_gives_up_on_a_call_that_never_lands_within_its_window(self):
        carrier = self.carrier()
        sid, _script, row = self.parked(carrier)
        carrier.wait_for_script(sid)
        with patch('odoo.addons.connect_apidaze.models.inbound.time.sleep', lambda _seconds: self.late(row)):
            self.rows._cron_look()
        self.assert_refused_quietly(carrier, sid)

    def test_a_parked_call_blocks_a_key_change(self):
        self.parked(self.carrier())
        self.assertTrue(self.config._has_open_intents())


@tagged('post_install', '-at_install')
class TestBrowserFallThrough(BrowserCase):
    """A browser step with another after it: the room lets the caller go, and the next fetch moves the call on."""

    def setUp(self):
        super().setUp()
        flow = self.env['connect.apidaze.callflow'].create({'name': 'Browser then forward', 'config_id': self.config.id})
        steps = self.env['connect.apidaze.callflow.step']
        steps.create({'callflow_id': flow.id, 'kind': 'person', 'user_id': self.user.id, 'sequence': 1})
        steps.create({'callflow_id': flow.id, 'kind': 'forward', 'forward_to': FORWARD, 'sequence': 2})
        self.number.callflow_id = flow

    def next_fetch(self, sid):
        """The fetch the carrier makes when the room lets the caller go. It says nothing of how the ring went."""
        return self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER))

    def assert_forwarded(self, script, row):
        work = fromstring(script).find('work')
        self.assertEqual([(child.tag, child.text) for child in work.find('dial')], [('number', FORWARD[1:])])
        self.assertEqual((row.stage, row.state, row.forward_legs), (1, 'open', 1))
        self.assertFalse(row.ring_ref or row.room or row.ring_ends or row.declined_user_ids)

    def test_an_unanswered_browser_ring_moves_to_the_next_step(self):
        carrier, sid, script, row = self.ring_call()
        work = fromstring(script).find('work')
        self.assertEqual([child.tag for child in work], ['ringback', 'conference'])
        # The first room lasts the confirmation window, and the fetch after it times the rest of the ring.
        self.assertEqual(int(work.find('conference').attrib[ROOM_BOUND]), CONFIRM_SECONDS)
        self.assertEqual(work.find('conference').text, row.room)
        ring_ref = row.ring_ref
        # The fetch that comes while the ring is still on puts the caller back in the room for what is left.
        again = fromstring(self.next_fetch(sid)).find('work')
        self.assertEqual([child.tag for child in again], ['ringback', 'conference'])
        self.assertEqual(again.find('conference').text, row.room)
        self.assertLessEqual(int(again.find('conference').attrib[ROOM_BOUND]), self.config.ring_limit)
        self.assertEqual(self.row(sid).ring_ref, ring_ref)
        # Nobody joins. The look tells the panel and leaves the caller to the carrier: no DELETE.
        row.write({'ring_ends': self.ago(1)})
        self.rows._cron_look()
        self.assertFalse(carrier.sent('DELETE'))
        self.assertEqual(self.states_of(self.user)[-1], ('ended', 'no_answer'))
        self.assert_forwarded(self.next_fetch(sid), self.row(sid))
        with self.assertRaises(UserError):
            self.answer(self.user, row)
        # The call is in the history once it ends, as the forward it reached, not as a ring nobody answered.
        carrier.hang_up(sid)
        self.settle()
        self.assertEqual(self.row(sid).ending, 'gone')
        self.assertNotEqual(self.channel(sid).call.status, 'no-answer')

    def test_a_caller_the_room_lets_go_before_the_look_decides_goes_back(self):
        carrier = self.carrier()
        sid, _script = self.incoming(carrier, confirm=False)
        row = self.row(sid)
        again = fromstring(self.next_fetch(sid)).find('work')
        self.assertEqual([child.tag for child in again], ['ringback', 'conference'])
        self.assertEqual((again.find('conference').text, int(again.find('conference').attrib[ROOM_BOUND])),
                         (row.room, CONFIRM_SECONDS))
        self.assertEqual(self.row(sid).state, 'parked')
        self.assertEqual([request.path for request in carrier.sent('GET')], ['calls/' + sid])
        self.assertFalse(self.rung())
        self.assertEqual(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER, exiting='true')), xml())
        with patch.object(carrier, '_get', return_value={'call_uuid': sid, 'callstate': 'ACTIVE', 'dest': 'elsewhere'}):
            self.assertEqual(self.next_fetch(sid), xml())
        self.rows._confirm(row.id)
        self.assertEqual(self.row(sid).state, 'open')
        self.assertEqual([uid for uid, _message in self.rung()], [self.user.id])
        # A fetch admitted while parked that finds the call rung since is answered as the ring's next fetch.
        script, _rec = self.rows._row(row.id)._park_again(carrier.calls[sid]['record'])
        late = fromstring(script).find('work').find('conference')
        self.assertEqual(late.text, row.room)
        self.assertLessEqual(int(late.attrib[ROOM_BOUND]), self.config.ring_limit)

    def test_an_answered_caller_the_stored_route_took_is_not_ended_with_the_browser(self):
        """The room lets an answered caller go and the GET cannot answer: the stored route takes the caller, never
        naming the room. The browser that answered is told the call ended, and its leaving does not end the caller."""
        carrier, sid, _script, row = self.ring_call()
        room = row.room
        params = carrier.join_fetch(self.answer(self.user, row))
        self.assertIn('<conference', self.fetch(params))
        self.rows._cron_look()
        self.assertTrue(self.row(sid).join_ids.leg_seen)
        with patch.object(carrier, '_get', side_effect=ProviderError('unreachable')):
            script = self.next_fetch(sid)
        self.assertNotIn(room, script)
        self.assertTrue(self.row(sid).stored_at)
        self.assertEqual(self.states_of(self.user)[-1], ('ended', 'hung_up'))
        carrier.hang_up(params['session_id'])
        self.rows._cron_look()
        self.assertFalse(carrier.sent('DELETE'))
        self.assertEqual(self.row(sid).state, 'open')

    def test_everyone_declining_moves_to_the_next_step(self):
        carrier, sid, _script, row = self.ring_call()
        self.rpc(self.user).apidaze_decline(row.ring_ref)
        self.assertTrue(self.row(sid)._unanswered_past_ring())
        self.rows._cron_look()
        self.assertFalse(carrier.sent('DELETE'))
        self.assert_forwarded(self.next_fetch(sid), self.row(sid))

    def test_a_caller_someone_joined_goes_back_to_the_room(self):
        carrier, sid, _script, row = self.ring_call()
        self.assertIn('<conference', self.join(carrier, self.answer(self.user, row)))
        script = self.next_fetch(sid)
        work = fromstring(script).find('work')
        self.assertEqual([(child.tag, child.text) for child in work], [('conference', row.room), ('hangup', None)])
        self.assertEqual((self.row(sid).stage, self.row(sid).answered_user_id), (0, self.user))

    def test_a_fetch_that_claims_an_ending_or_a_call_that_left_moves_nothing(self):
        carrier, sid, _script, row = self.ring_call()
        row.write({'ring_ends': self.ago(1)})
        self.assertEqual(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER, exiting='true')), xml())
        carrier.hang_up(sid)
        self.assertEqual(self.next_fetch(sid), xml())
        self.assertEqual(self.row(sid).stage, 0)
        self.assertEqual(self.row(sid).forward_legs, 0)
