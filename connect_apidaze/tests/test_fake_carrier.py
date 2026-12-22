"""Pins each fake carrier mode against the real Client and the real intent model."""
import io
import json
from unittest.mock import patch
from uuid import uuid4
from xml.etree.ElementTree import fromstring

import requests

from odoo.tests import TransactionCase, new_test_user, tagged
from ..tools.client import Client, ProviderError
from ..tools.policy import child_ids, digest, verified_call, xml
from . import fake_carrier
from .fake_carrier import FLOOD_FETCHES, MODES, OVERFLOW_CHILDREN, FakeCarrier
from .fixtures import BEARER, CALLER, DESTINATION, OTHER_CONFIG_NUMBER, SEAT, build_line, live_carrier

NONCE = 'n' * 43


def outcome(call):
    try:
        return 'returned', call()
    except ProviderError as exc:
        return 'raised', exc.code


@tagged('post_install', '-at_install')
class TestFakeCarrier(TransactionCase):
    PINNED = {
        'default', 'bare_ack', 'post_ok_uuid', 'post_blocks', 'non_json', 'bridge_success',
        'bridge_answer', 'destination_absent_on_refetch', 'delete_not_propagating',
        'absent_late_after_delete', 'absent_before_ready', 'children_one', 'children_absent',
        'children_wrapped', 'children_foreign_parent', 'children_malformed_uuid',
        'children_include_parent', 'children_duplicate', 'children_overflow', 'unreachable',
        'flood', 'forged_session', 'another_live_call', 'number_on_another_config',
        'sip_user_only', 'sip_caller_id', 'sip_user_host_port', 'sip_bare', 'sip_address_only', 'sip_other_leg',
        'sip_other_leg_no_value', 'sip_other_nonce',
    }

    def setUp(self):
        super().setUp()
        live_carrier(self)
        self.user = new_test_user(self.env, login='fake_carrier_agent',
                                  groups='base.group_user,connect.group_user')
        self.config, self.endpoint = build_line(self.env, self.user)
        self.config._turn_on_dialing()
        self.intents = self.env['connect.apidaze.intent']
        self.settings = self.env['connect.settings'].with_user(self.user)
        self.key = 'k' * 43
        self.client = Client('synthetic-app', 'synthetic-secret')
        for active in (
                patch.object(type(self.intents), '_transaction', lambda model, fn: fn(model.env)),):
            active.start()
            self.addCleanup(active.stop)

    # The real production path, through the real Client.
    def carrier(self, mode='default', **kwargs):
        carrier = FakeCarrier(mode, **kwargs).start()
        self.addCleanup(carrier.stop)
        return carrier

    def place(self):
        return self.client.originate(SEAT, CALLER, NONCE, 'US-EAST')

    def originate(self):
        return self.settings.originate_call(DESTINATION, idempotency_key=self.key)

    def cancel(self):
        return self.settings._apidaze_end_call(self.key)

    def fetch(self, params):
        return self.intents._callback(self.config.id, BEARER, params)

    def intent(self):
        return self.intents.search([('key', '=', self.key), ('user_id', '=', self.user.id)])

    def assertDials(self, script):
        self.assertIsNotNone(fromstring(script).find('./work/dial'))

    def assertHangsUp(self, script):
        self.assertEqual(script, xml())

    def verified(self, raw, sid):
        return verified_call(raw, sid, digest(NONCE), SEAT)

    # The catalog
    def test_every_mode_is_pinned(self):
        self.assertEqual(set(MODES), self.PINNED)
        with self.assertRaises(KeyError):
            FakeCarrier('no_such_mode')

    def test_default_shape_holds_the_fields_the_code_reads(self):
        with FakeCarrier() as carrier:
            posted = self.place()
            got = self.client.call(carrier.last_sid)
        self.assertEqual(set(posted), {'ok'})
        self.assertEqual(set(got), {'call_uuid', 'dest', 'cid_num', 'callstate'})
        self.assertEqual(got['call_uuid'], carrier.last_sid)
        self.assertEqual(got['dest'], NONCE)
        self.assertEqual(got['cid_num'], SEAT)
        self.assertEqual(got['callstate'], 'ACTIVE')
        self.assertTrue(self.verified(got, carrier.last_sid))

    def test_real_network_is_never_touched_and_no_secret_is_kept(self):
        with patch.object(requests.Session, 'send', side_effect=AssertionError('network')) as send, \
                FakeCarrier() as carrier:
            self.place()
            self.client.call(carrier.last_sid)
            self.client.children(carrier.last_sid)
            self.client.hangup(carrier.last_sid)
        send.assert_not_called()
        self.assertEqual([r.method for r in carrier.requests], ['POST', 'GET', 'GET', 'DELETE'])
        self.assertEqual({r.api_key for r in carrier.requests}, {'synthetic-app'})
        self.assertNotIn('synthetic-secret', repr(carrier.requests))

    def test_a_request_the_fake_does_not_know_fails_when_it_stops(self):
        carrier = FakeCarrier().start()
        self.assertEqual(outcome(lambda: self.client._request('GET', 'applications')), ('raised', 'unknown'))
        with self.assertRaisesRegex(AssertionError, 'applications'):
            carrier.stop()

    def test_outcomes_match_the_real_request_on_the_wire(self):
        def wire(status=200, body=b'', error=None):
            def send(session, request, **kwargs):
                if error:
                    raise error
                response = requests.Response()
                response.status_code = status
                response.raw = io.BytesIO(body)
                return response
            return patch.object(requests.Session, 'send', send)
        unknown_sid = str(uuid4())
        ack = json.dumps({'ok': 'synthetic-acknowledgment'}).encode()
        cases = [
            ('default', self.place, wire(body=ack)),
            ('post_blocks', self.place, wire(error=requests.ReadTimeout())),
            ('non_json', self.place, wire(body=b'<html>')),
            ('non_json', lambda: self.client.call(unknown_sid), wire(body=b'<html>')),
            ('unreachable', self.place, wire(error=requests.ConnectionError())),
            ('default', lambda: self.client.call(unknown_sid), wire(404)),
            ('default', lambda: self.client.children(unknown_sid), wire(404)),
            ('default', lambda: self.client.hangup(unknown_sid), wire(404)),
        ]
        for mode, call, stub in cases:
            with self.subTest(mode=mode):
                with stub:
                    real = outcome(call)
                with FakeCarrier(mode):
                    fake = outcome(call)
                self.assertEqual(real, fake)

    # POST
    def test_default_call_runs_end_to_end_on_real_models(self):
        carrier = self.carrier()
        self.assertEqual(self.originate()['state'], 'unknown')
        self.assertFalse(self.intent().sid)
        self.assertEqual(carrier.sent('POST')[0].body['call_to'], SEAT)
        self.assertDials(self.fetch(carrier.fetches()[0]))
        self.assertEqual((self.intent().state, self.intent().sid), ('dialing', carrier.last_sid))
        self.assertEqual(self.cancel()['state'], 'completed')
        self.assertEqual([r.path for r in carrier.sent('DELETE')], ['calls/' + carrier.last_sid])
        self.assertEqual(self.intent().cleanup_receipts, {carrier.last_sid: 'absent'})
        self.originate()
        self.assertEqual(len(carrier.sent('POST')), 1)

    def test_bare_ack(self):
        carrier = self.carrier('bare_ack')
        self.assertEqual(self.place(), {'ok': 'synthetic-acknowledgment'})
        self.assertNotEqual(self.place()['ok'], carrier.last_sid)

    def test_post_ok_uuid_is_a_candidate_with_no_authority(self):
        carrier = self.carrier('post_ok_uuid')
        self.assertEqual(self.originate()['state'], 'unknown')
        self.assertEqual(carrier.sent('POST')[0].api_key, 'synthetic-app')
        self.assertFalse(self.intent().sid)
        self.assertEqual(self.place()['ok'], carrier.last_sid)

    def test_post_blocks_past_the_read_timeout_after_placing_the_call(self):
        answered = []

        def leg_one_answers(carrier, sid):
            answered.append(self.fetch(carrier.fetches(sid)[0]))
        carrier = self.carrier('post_blocks', on_post=leg_one_answers)
        self.assertEqual(self.originate()['state'], 'dialing')
        self.assertDials(answered[0])
        self.assertEqual(self.intent().sid, carrier.last_sid)
        self.assertEqual(outcome(self.place), ('raised', 'unreachable'))
        self.assertEqual(len(carrier.calls), 2)
        self.assertEqual(len(carrier.sent('POST')), 2)

    def test_non_json_is_unknown_and_never_success(self):
        carrier = self.carrier('non_json')
        self.assertEqual(self.originate()['state'], 'unknown')
        self.assertFalse(self.intent().sid)
        self.assertTrue(carrier.calls)
        self.assertEqual(outcome(lambda: self.client.call(carrier.last_sid)), ('raised', 'unknown'))
        self.assertEqual(outcome(lambda: self.client.children(carrier.last_sid)), ('raised', 'unknown'))
        self.assertHangsUp(self.fetch(carrier.fetches()[0]))
        self.assertEqual(outcome(lambda: self.client.hangup(carrier.last_sid)), ('returned', None))

    def test_unreachable_places_nothing_and_never_retries(self):
        carrier = self.carrier('unreachable')
        self.assertEqual(self.originate()['state'], 'unknown')
        self.originate()
        self.assertEqual(len(carrier.sent('POST')), 1)
        self.assertFalse(carrier.calls)
        self.assertEqual(carrier.fetches(), [])
        self.assertEqual(outcome(lambda: self.client.call(str(uuid4()))), ('raised', 'unreachable'))
        self.assertEqual(self.cancel()['state'], 'cancel_pending')
        self.assertFalse(carrier.sent('DELETE'))

    # Script fetches
    def test_bridge_status_refetch_hangs_up(self):
        for mode, status in (('bridge_success', 'SUCCESS'), ('bridge_answer', 'ANSWER')):
            with self.subTest(mode=mode), FakeCarrier(mode) as carrier:
                self.key = (mode + 'k' * 43)[:43]
                self.settings.originate_call(DESTINATION, idempotency_key=self.key)
                first, refetch = carrier.fetches()
                self.assertNotIn('bridge_status', first)
                self.assertEqual(refetch['bridge_status'], status)
                self.assertDials(self.fetch(first))
                self.assertHangsUp(self.fetch(refetch))
                self.assertEqual(self.cancel()['state'], 'completed')

    def test_bridge_status_on_a_first_fetch_fences_the_call(self):
        carrier = self.carrier('bridge_answer')
        self.originate()
        self.assertHangsUp(self.fetch(carrier.fetches()[1]))
        self.assertEqual(self.intent().state, 'cancel_pending')
        self.assertTrue(self.intent().stop)

    def test_destination_absent_on_refetch_hangs_up(self):
        carrier = self.carrier('destination_absent_on_refetch')
        self.originate()
        first, refetch = carrier.fetches()
        self.assertNotIn('destination_number', refetch)
        self.assertEqual(refetch['session_id'], carrier.last_sid)
        self.assertDials(self.fetch(first))
        self.assertHangsUp(self.fetch(refetch))

    def test_flood_dials_once_and_is_bounded(self):
        carrier = self.carrier('flood')
        self.originate()
        fetches = carrier.fetches()
        self.assertEqual(len(fetches), FLOOD_FETCHES)
        scripts = [self.fetch(params) for params in fetches]
        self.assertEqual(sum(script != xml() for script in scripts), 1)
        self.assertLessEqual(len(carrier.sent('GET')), 3)

    def test_forged_session_is_absent_and_attaches_nothing(self):
        carrier = self.carrier('forged_session')
        self.originate()
        (forged,) = carrier.fetches()
        self.assertNotEqual(forged['session_id'], carrier.last_sid)
        self.assertNotIn(forged['session_id'], carrier.calls)
        self.assertHangsUp(self.fetch(forged))
        self.assertFalse(self.intent().sid)
        self.assertEqual([r.path for r in carrier.sent('GET')], ['calls/' + forged['session_id']])
        self.assertFalse(carrier.sent('DELETE'))

    def test_number_on_another_config_does_not_end_a_sip_call_whose_one_time_value_matches(self):
        carrier = self.carrier('number_on_another_config')
        self.originate()
        self.assertEqual(self.client.call(carrier.last_sid)['cid_num'], OTHER_CONFIG_NUMBER)
        self.assertDials(self.fetch(carrier.fetches()[0]))
        self.assertEqual(self.intent().leg_seen, {'call': 'matched', 'nonce': 'matched', 'endpoint': 'other'})

    def test_another_live_call_is_a_stranger_with_foreign_values_and_the_real_call_is_second(self):
        carrier = self.carrier('another_live_call')
        self.originate()
        forged, genuine = carrier.fetches()
        self.assertNotEqual(forged['session_id'], carrier.last_sid)
        self.assertEqual(genuine['session_id'], carrier.last_sid)
        self.assertEqual(forged['destination_number'], genuine['destination_number'])
        stranger = self.client.call(forged['session_id'])
        self.assertEqual((stranger['dest'], stranger['cid_num']), (fake_carrier.FOREIGN_VALUE, fake_carrier.FOREIGN_LEG))

    def test_the_leg_modes_change_only_what_a_read_shows_of_the_leg_and_the_one_time_value(self):
        user_part = SEAT.split('@')[0]
        for mode, cid_num, dest in (
                ('default', SEAT, NONCE), ('sip_user_only', user_part, NONCE),
                ('sip_caller_id', CALLER[1:], NONCE), ('sip_user_host_port', user_part + '@10.0.0.1:5060', NONCE),
                ('sip_bare', None, None), ('sip_address_only', SEAT, None),
                ('sip_other_leg', fake_carrier.FOREIGN_LEG, NONCE),
                ('sip_other_leg_no_value', fake_carrier.FOREIGN_LEG, None),
                ('sip_other_nonce', SEAT, fake_carrier.FOREIGN_VALUE)):
            with self.subTest(mode=mode), FakeCarrier(mode) as carrier:
                self.client.originate(SEAT, CALLER, NONCE, 'US-EAST')
                got = self.client.call(carrier.last_sid)
                self.assertEqual((got.get('cid_num'), got.get('dest')), (cid_num, dest))
                self.assertEqual(got['call_uuid'], carrier.last_sid)
                self.assertEqual(got['callstate'], 'ACTIVE')

    # DELETE and 404 timing
    def test_delete_not_propagating_never_completes(self):
        carrier = self.carrier('delete_not_propagating')
        self.originate()
        self.assertDials(self.fetch(carrier.fetches()[0]))
        for _unused in range(3):
            self.assertEqual(self.cancel()['state'], 'cancel_pending')
        self.assertEqual(self.intent().cleanup_receipts, {carrier.last_sid: 'delete_acknowledged'})
        self.assertEqual(len(carrier.sent('DELETE')), 3)
        self.assertEqual(self.client.call(carrier.last_sid)['callstate'], 'ACTIVE')

    def test_absent_late_after_delete_completes_on_the_third_cleanup(self):
        carrier = self.carrier('absent_late_after_delete')
        self.originate()
        self.assertDials(self.fetch(carrier.fetches()[0]))
        self.assertEqual([self.cancel()['state'] for _unused in range(3)],
                         ['cancel_pending', 'cancel_pending', 'completed'])
        self.assertEqual(self.intent().cleanup_receipts, {carrier.last_sid: 'absent'})

    def test_absent_before_ready_answers_404_then_the_call(self):
        carrier = self.carrier('absent_before_ready')
        self.originate()
        self.assertHangsUp(self.fetch(carrier.fetches()[0]))
        self.assertFalse(self.intent().sid)
        self.assertEqual(outcome(lambda: self.client.call(carrier.last_sid)), ('raised', 'absent'))
        self.assertEqual(self.client.call(carrier.last_sid)['call_uuid'], carrier.last_sid)

    # Child shapes
    def children(self, mode):
        carrier = FakeCarrier(mode)
        with carrier:
            self.place()
            parent = carrier.last_sid
            verdict = outcome(lambda: child_ids(self.client.children(parent), parent))
            raw = outcome(lambda: self.client.children(parent))[1]
        return carrier, parent, verdict, raw

    def test_child_shapes(self):
        carrier, parent, verdict, raw = self.children('children_one')
        self.assertEqual(verdict, ('returned', list(carrier.calls[parent]['children'])))
        self.assertEqual(len(raw), 1)
        self.assertEqual(self.children('children_absent')[2], ('raised', 'absent'))
        refused = ('raised', 'unverified_children')
        for mode in ('children_wrapped', 'children_foreign_parent', 'children_include_parent',
                     'children_duplicate', 'children_overflow'):
            with self.subTest(mode=mode):
                self.assertEqual(self.children(mode)[2], refused)
        self.assertEqual(self.children('children_malformed_uuid')[2], ('raised', 'invalid_call'))
        self.assertIsInstance(self.children('children_wrapped')[3], dict)
        self.assertEqual(len(self.children('children_overflow')[3]), OVERFLOW_CHILDREN)

    def test_child_leg_is_deleted_with_its_parent(self):
        carrier = self.carrier('children_one')
        self.originate()
        parent = carrier.last_sid
        child = carrier.calls[parent]['children'][0]
        self.assertDials(self.fetch(carrier.fetches()[0]))
        self.assertEqual(self.cancel()['state'], 'completed')
        self.assertEqual([r.path for r in carrier.sent('DELETE')], ['calls/' + child, 'calls/' + parent])
        self.assertEqual(self.intent().children, [child])
        self.assertFalse(carrier.calls)

    def test_absent_children_of_a_live_call_keep_cleanup_open(self):
        carrier = self.carrier('children_absent')
        self.originate()
        self.assertDials(self.fetch(carrier.fetches()[0]))
        self.assertEqual(self.cancel()['state'], 'cancel_pending')

    def test_a_browser_leg_is_a_call_the_fetch_names_and_a_read_shows_as_the_leg_or_the_forged_number(self):
        carrier = self.carrier()
        sid, params = carrier.browser_leg('p' * 43, '+12025550199', CALLER)
        self.assertEqual((params['session_id'], params['destination_number'], params['caller']),
                         (sid, '+12025550199', CALLER))
        self.assertEqual(params['connect_join'], 'p' * 43)
        self.assertEqual(carrier.calls[sid]['record']['dest'], 'browser-leg')
        sid, params = carrier.browser_leg('p' * 43, '+12025550199', CALLER, key='x_connect_join', shows='called')
        self.assertEqual(carrier.calls[sid]['record']['dest'], '12025550199')
        self.assertEqual(params['x_connect_join'], 'p' * 43)
        self.assertNotIn('connect_join', params)
