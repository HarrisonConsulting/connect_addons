"""An ordinary call rings the person's SIP phone first and then the number dialed, on the fake carrier.

The line's number is only the caller ID. What a read of the call shows of a SIP leg is a mode of the
fake carrier.
"""
import json
from xml.etree.ElementTree import fromstring

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from ..tools import words
from ..tools.dial_policy import EMERGENCY, OWN_NUMBER, USER_CAP
from ..tools.policy import xml
from .call_case import CallCase
from .fake_carrier import FOREIGN_LEG, FOREIGN_VALUE
from .fixtures import CALLER, CELL, DESTINATION, ENDPOINT, SEAT, browser_seat, make_endpoint, record_call

ANSWERED = {'call': 'matched', 'nonce': 'matched', 'endpoint': 'matched'}


@tagged('post_install', '-at_install')
class TestSeatCall(CallCase):
    def dial_of(self, script):
        dial = fromstring(script).find('./work/dial')
        self.assertIsNotNone(dial, script)
        return dial

    # What rings
    def test_the_sip_phone_rings_first_and_the_line_number_is_only_the_caller_id(self):
        carrier = self.carrier()
        self.place()
        (post,) = carrier.sent('POST')
        self.assertEqual((post.body['type'], post.body['call_to'], post.body['call_from']),
                         ('sipaccount', SEAT, CALLER[1:]))
        self.assertEqual(post.body['webhook_caller_id'], SEAT)
        self.assertNotIn(CELL[1:], json.dumps(post.body))
        self.assertNotIn(ENDPOINT[1:], json.dumps(post.body))
        script = self.fetch(carrier.fetches()[0])
        work = fromstring(script).find('work')
        self.assertEqual([child.tag for child in work], ['dial', 'hangup'])
        dial = work.find('dial')
        self.assertEqual(dial.get('caller-id-number'), CALLER[1:])
        self.assertEqual([(child.tag, child.text) for child in dial], [('number', DESTINATION[1:])])
        rec = self.intent()
        self.assertEqual((rec.state, rec.endpoint, rec.sid, rec.consumed),
                         ('dialing', SEAT, carrier.last_sid, True))
        self.assertTrue(rec.answered_at)
        self.assertEqual(self.words(), [('calling', ''), ('first_leg_answered', '')])

    def test_answering_the_sip_phone_dials_without_a_prompt(self):
        carrier = self.carrier()
        self.place()
        script = self.fetch(carrier.fetches()[0])
        for gone in ('<bind', '<speak', '<answer', 'Press 1'):
            self.assertNotIn(gone, script)

    def test_the_call_is_dialed_once_and_a_second_fetch_is_hung_up_on(self):
        carrier = self.carrier()
        self.place()
        first = carrier.fetches()[0]
        self.assertIn('<dial ', self.fetch(first))
        self.assertEqual(self.fetch(first), xml())
        self.assertEqual(len(carrier.sent('GET')), 1)

    # What a read of the SIP leg shows
    def test_a_read_that_shows_only_the_user_part_still_dials(self):
        carrier = self.carrier('sip_user_only')
        self.place()
        self.assertIn('<dial ', self.fetch(carrier.fetches()[0]))
        self.assertEqual(self.intent().leg_seen, ANSWERED)

    def test_a_read_that_shows_the_address_with_a_host_and_port_still_dials(self):
        carrier = self.carrier('sip_user_host_port')
        self.place()
        self.assertIn('<dial ', self.fetch(carrier.fetches()[0]))
        self.assertEqual(self.intent().leg_seen, ANSWERED)

    def test_a_read_whose_phone_field_holds_the_caller_id_digits_still_dials(self):
        carrier = self.carrier('sip_caller_id')
        self.place()
        self.assertIn('<dial ', self.fetch(carrier.fetches()[0]))
        self.assertEqual(self.intent().leg_seen, dict(ANSWERED, endpoint='other'))
        self.assertTrue(self.config.dial_enabled)

    def test_a_read_that_shows_another_phone_but_the_right_value_dials_and_says_so_in_words(self):
        carrier = self.carrier('sip_other_leg')
        self.place()
        self.assertIn('<dial ', self.fetch(carrier.fetches()[0]))
        self.assertEqual(self.intent().leg_seen, dict(ANSWERED, endpoint='other'))
        self.assertNotIn(FOREIGN_LEG, json.dumps(self.intent().leg_seen))
        self.assertTrue(self.config.dial_enabled)

    def test_a_read_that_shows_the_address_and_no_value_dials(self):
        carrier = self.carrier('sip_address_only')
        self.place()
        self.assertIn('<dial ', self.fetch(carrier.fetches()[0]))
        self.assertEqual(self.intent().leg_seen, dict(ANSWERED, nonce='absent'))

    def test_a_read_that_shows_neither_the_address_nor_the_value_is_refused_quietly_and_turns_nothing_off(self):
        carrier = self.carrier('sip_bare')
        self.place()
        with self.assertLogs('odoo.addons.connect_apidaze.models.intent', level='WARNING') as logged:
            script = self.fetch(carrier.fetches()[0])
        self.assertEqual(script, xml())
        rec = self.intent()
        self.assertEqual((rec.state, rec.stop, rec.consumed, rec.answered_at), ('unknown', False, False, False))
        self.assertTrue(self.config.dial_enabled)
        text = ' '.join(logged.output)
        for private in (SEAT, carrier.last_sid, DESTINATION):
            self.assertNotIn(private, text)

    def test_a_read_that_shows_another_phone_and_no_value_is_refused_quietly(self):
        carrier = self.carrier('sip_other_leg_no_value')
        self.place()
        with self.assertLogs('odoo.addons.connect_apidaze.models.intent', level='WARNING'):
            script = self.fetch(carrier.fetches()[0])
        self.assertEqual(script, xml())
        rec = self.intent()
        self.assertEqual((rec.state, rec.stop, rec.consumed, rec.answered_at), ('unknown', False, False, False))
        self.assertFalse(carrier.sent('DELETE'))

    def test_a_read_with_no_value_and_another_phone_after_the_call_is_pinned_ends_the_call_and_says_so(self):
        carrier = self.carrier()
        self.place()
        record = carrier.calls[carrier.last_sid]['record']
        record['callstate'] = 'RINGING'
        first = carrier.fetches()[0]
        self.assertEqual(self.fetch(first), xml())
        self.assertEqual(self.intent().sid, carrier.last_sid)
        record['callstate'] = 'ACTIVE'
        del record['dest']
        record['cid_num'] = FOREIGN_LEG
        with self.assertLogs('odoo.addons.connect_apidaze.models.intent', level='WARNING'):
            self.assertEqual(self.fetch(first), xml())
        rec = self.intent()
        self.assertEqual((rec.state, rec.stop, rec.consumed), ('cancel_pending', True, True))
        self.assertEqual(rec.leg_seen, dict(ANSWERED, nonce='absent', endpoint='other'))
        self.assertEqual(self.words()[-1], ('failed', 'unconfirmed'))
        self.assertFalse(rec.answered_at)

    def test_a_read_with_another_value_before_the_call_is_pinned_writes_nothing(self):
        carrier = self.carrier('sip_other_nonce')
        self.place()
        with self.assertLogs('odoo.addons.connect_apidaze.models.intent', level='WARNING') as logged:
            script = self.fetch(carrier.fetches()[0])
        self.assertEqual(script, xml())
        rec = self.intent()
        self.assertEqual((rec.state, rec.stop, rec.consumed, rec.sid, rec.leg_seen), ('unknown', False, False, False, False))
        self.assertFalse(carrier.sent('DELETE'))
        self.assertEqual(self.words(), [('calling', '')])
        text = ' '.join(logged.output)
        for private in (FOREIGN_VALUE, SEAT, carrier.last_sid):
            self.assertNotIn(private, text)

    def test_a_read_with_another_value_after_the_call_is_pinned_ends_the_call_and_says_so(self):
        carrier = self.carrier()
        self.place()
        record = carrier.calls[carrier.last_sid]['record']
        record['callstate'] = 'RINGING'
        first = carrier.fetches()[0]
        self.assertEqual(self.fetch(first), xml())
        self.assertEqual(self.intent().sid, carrier.last_sid, 'A read that matches the call pins it before it is answered.')
        record['callstate'] = 'ACTIVE'
        record['dest'] = FOREIGN_VALUE
        with self.assertLogs('odoo.addons.connect_apidaze.models.intent', level='WARNING'):
            self.assertEqual(self.fetch(first), xml())
        rec = self.intent()
        self.assertEqual((rec.state, rec.stop, rec.consumed), ('cancel_pending', True, True))
        self.assertEqual(rec.leg_seen, dict(ANSWERED, nonce='other'))
        self.assertEqual(self.words()[-1], ('failed', 'unconfirmed'))
        self.assertFalse(rec.answered_at)

    # A forged fetch
    def test_a_fetch_naming_another_live_call_leaves_the_row_alone_and_the_genuine_fetch_still_dials(self):
        carrier = self.carrier('another_live_call')
        self.place()
        forged, genuine = carrier.fetches()
        self.assertNotEqual(forged['session_id'], genuine['session_id'])
        with self.assertLogs('odoo.addons.connect_apidaze.models.intent', level='WARNING'):
            self.assertEqual(self.fetch(forged), xml())
        rec = self.intent()
        self.assertEqual((rec.state, rec.stop, rec.consumed, rec.sid, rec.leg_seen), ('unknown', False, False, False, False))
        self.assertFalse(carrier.sent('DELETE'), 'A forgery cannot end any call.')
        self.assertEqual([r.path for r in carrier.sent('GET')], ['calls/' + forged['session_id']])
        self.assertIn('<dial ', self.fetch(genuine))
        rec = self.intent()
        self.assertEqual((rec.state, rec.sid), ('dialing', carrier.last_sid))
        self.assertFalse(carrier.sent('DELETE'))

    def test_a_forged_fetch_that_says_the_call_is_ending_closes_the_row_to_a_dial_but_pins_nothing(self):
        # The one forgery that writes: an ending fetch is never answered with a dial, so it uses the row up.
        carrier = self.carrier('another_live_call')
        self.place()
        forged, genuine = carrier.fetches()
        with self.assertLogs('odoo.addons.connect_apidaze.models.intent', level='WARNING'):
            self.assertEqual(self.fetch(dict(forged, exiting='true', bridge_status='SUCCESS')), xml())
        rec = self.intent()
        self.assertEqual((rec.consumed, rec.stop, rec.sid, rec.leg_seen), (True, False, False, False))
        self.assertFalse(carrier.sent('DELETE'), 'A forgery cannot end any call.')
        self.assertEqual(self.fetch(genuine), xml(), 'The genuine fetch is never given a dial after it.')

    def test_a_panel_candidate_is_pinned_only_on_the_one_time_value(self):
        carrier = self.carrier('sip_address_only')
        self.place()
        with self.assertRaises(AccessError):
            self.intents.with_user(self.user)._reconcile(self.key, self.env.company.id, candidate_sid=carrier.last_sid)
        self.assertFalse(self.intent().sid)
        self.assertIn('<dial ', self.fetch(carrier.fetches()[0]), 'The carrier-driven fetch still relies on the address.')

    def test_a_fetch_naming_a_call_the_carrier_never_had_writes_nothing(self):
        carrier = self.carrier('forged_session')
        self.place()
        (forged,) = carrier.fetches()
        self.assertEqual(self.fetch(forged), xml())
        rec = self.intent()
        self.assertEqual((rec.state, rec.stop, rec.sid, rec.leg_seen), ('unknown', False, False, False))
        self.assertFalse(carrier.sent('DELETE'))

    # Who rings
    def test_two_approved_sip_phones_refuse(self):
        make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': self.user.id, 'endpoint_type': 'sipaccount',
            'identity': 'second5074@sip.connect.invalid', 'caller_id': CALLER, 'approved': True})
        carrier = self.carrier()
        with self.assertRaisesRegex(AccessError, words.MANY_SEATS):
            self.settings._apidaze_place_call(DESTINATION, self.key)
        self.assertFalse(carrier.requests)

    def test_a_sip_phone_nobody_approved_does_not_ring(self):
        self.endpoint.write({'approved': False})
        carrier = self.carrier()
        with self.assertRaisesRegex(AccessError, words.NO_SEAT):
            self.settings._apidaze_place_call(DESTINATION, self.key)
        self.assertFalse(carrier.requests)

    # What still holds
    def test_destination_policy_caps_and_talk_limit_still_apply(self):
        carrier = self.carrier()
        for destination, said in (('911', EMERGENCY), (CALLER, OWN_NUMBER)):
            with self.subTest(destination), self.assertRaises(UserError) as caught:
                self.settings._apidaze_place_call(destination, self.key)
            self.assertEqual(str(caught.exception), said)
        self.assertFalse(carrier.requests)
        self.env['ir.config_parameter'].sudo().set_param('connect.call_duration_limit', False)
        self.config.write({'calls_per_user_hour': 1, 'talk_limit': 45})
        record_call(self.env, self.endpoint)
        with self.assertRaises(UserError) as caught:
            self.place()
        self.assertEqual(str(caught.exception), USER_CAP)
        self.assertFalse(carrier.requests)
        self.config.write({'calls_per_user_hour': 5})
        self.intents.sudo().search([]).write({'state': 'completed'})
        self.place()
        dial = self.dial_of(self.fetch(carrier.fetches()[0]))
        self.assertEqual(dial.get('max-call-duration'), str(self.config._talk_seconds()))
        self.assertEqual(dial.get('max-call-duration'), '45')

    def test_turning_calling_off_does_not_stop_an_ordinary_call(self):
        self.config.write({'dial_enabled': False})
        carrier = self.carrier()
        self.place()
        self.assertIn('<dial ', self.fetch(carrier.fetches()[0]))

    # Which seats count
    def test_the_seat_lookup_finds_a_sip_phone_or_a_browser_seat_and_nothing_else(self):
        """One approved seat of either kind is the person's seat."""
        people = self.user.connect_user
        self.assertEqual(people._apidaze_seat(self.config), self.endpoint)
        self.endpoint.write({'approved': False})
        self.assertFalse(people._apidaze_seat(self.config))
        seat = browser_seat(self.config, self.user, CALLER)
        self.assertEqual(people._apidaze_seat(self.config), seat)
        self.assertEqual(self.config._ringable_phone(self.user), seat)
        seat.write({'active': False})
        self.assertFalse(people._apidaze_seat(self.config))
        self.assertFalse(self.config._ringable_phone(self.user))

    def test_a_browser_seat_places_no_call_from_the_server(self):
        """A browser seat is rung in the browser. A call placed from the server needs a SIP phone."""
        self.endpoint.write({'approved': False})
        browser_seat(self.config, self.user, CALLER)
        carrier = self.carrier()
        with self.assertRaises(UserError):
            self.settings._apidaze_place_call(DESTINATION, self.key)
        self.assertFalse(carrier.requests)
        self.assertFalse(self.intent())
