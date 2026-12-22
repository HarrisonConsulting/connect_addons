"""A person's first answered call and readiness, and what the administrator reads about them.

Nothing here asks the phone service for anything it does not already ask in the tests this builds on.
"""
import inspect
from datetime import timedelta
from uuid import uuid4

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from ..models.config import _READINESS
from ..tools import words
from ..tools.privacy import last4
from .deck_helpers import whole_numbers
from .fixtures import CALLER, browser_seat
from .test_browser_inbound import BrowserCase
from .test_line_assignment import LISTED, LineCase


def record_readiness(seat, **values):
    """Write what only Connect writes, the way Connect does."""
    return seat.sudo().with_context(connect_apidaze_readiness=_READINESS).write(values)


@tagged('post_install', '-at_install')
class TestFirstCallAt(BrowserCase):
    def test_it_is_set_once_by_the_first_answered_call(self):
        self.assertFalse(self.seat.first_call_at)
        carrier, sid, _script, row = self.ring_call()
        self.join(carrier, self.answer(self.user, row))
        self.seat.invalidate_recordset()
        self.assertEqual(self.seat.first_call_at, self.row(sid).answered_at)
        earlier = fields.Datetime.now() - timedelta(days=3)
        record_readiness(self.seat, first_call_at=earlier)
        sid2, _script2 = self.incoming(carrier)
        row2 = self.row(sid2)
        self.join(carrier, self.answer(self.user, row2))
        self.assertTrue(self.row(sid2).answered_user_id)
        self.seat.invalidate_recordset()
        self.assertEqual(self.seat.first_call_at, earlier)
        self.assertEqual(carrier.unexpected, [])

    def test_a_declined_call_does_not_set_it(self):
        _carrier, _sid, _script, row = self.ring_call()
        self.rpc(self.user).apidaze_decline(row.ring_ref)
        self.seat.invalidate_recordset()
        self.assertFalse(self.seat.first_call_at)

    def test_a_call_the_phone_service_never_confirmed_does_not_set_it(self):
        carrier = self.carrier()
        sid, _script = self.incoming(carrier, confirm=False)
        parked = self.row(sid)
        self.assertEqual(parked.state, 'parked')
        parked._refuse()
        self.seat.invalidate_recordset()
        self.assertEqual((parked.ending, self.seat.first_call_at), ('refused', False))

    def test_a_new_address_or_caller_id_clears_what_the_seat_said(self):
        record_readiness(self.seat, ready_at=fields.Datetime.now(), mic_ok=True, first_call_at=fields.Datetime.now())
        self.seat.write({'caller_id': '+12025550177'})
        self.assertEqual((self.seat.ready_at, self.seat.mic_ok, self.seat.first_call_at), (False, False, False))

    def test_nothing_a_request_sends_can_write_them(self):
        now = fields.Datetime.now()
        for name, value in (('ready_at', now), ('mic_ok', True), ('first_call_at', now)):
            with self.subTest(name=name):
                with self.assertRaises(AccessError):
                    self.seat.write({name: value})
                with self.assertRaises(AccessError):
                    self.seat.sudo().write({name: value})
                with self.assertRaises(AccessError):
                    self.seat.with_context(connect_apidaze_readiness=object()).write({name: value})
        with self.assertRaises(AccessError):
            self.env['connect.apidaze.endpoint'].sudo().create({
                'config_id': self.config.id, 'user_id': self.user.id, 'endpoint_type': 'sipaccount',
                'identity': 'other5075@sip.connect.invalid', 'caller_id': CALLER, 'ready_at': now})


@tagged('post_install', '-at_install')
class TestReady(BrowserCase):
    def test_the_browser_says_it_is_ready_on_its_own_seat_only(self):
        second = self.person('second')
        second_seat = self.seat_of(second)
        self.assertEqual(self.rpc(self.user).apidaze_ready(True, True), {})
        self.seat.invalidate_recordset()
        self.assertTrue(self.seat.ready_at and self.seat.mic_ok)
        self.assertEqual((second_seat.ready_at, second_seat.mic_ok), (False, False))

    def test_a_blocked_microphone_or_socket_is_not_ready(self):
        self.rpc(self.user).apidaze_ready(False, True)
        self.seat.invalidate_recordset()
        self.assertEqual((self.seat.ready_at, self.seat.mic_ok), (False, False))
        self.rpc(self.user).apidaze_ready(True, False)
        self.seat.invalidate_recordset()
        self.assertEqual((self.seat.ready_at, self.seat.mic_ok), (False, True))

    def test_no_seat_is_a_silent_nothing(self):
        stranger = self.person('stranger')
        self.assertEqual(self.rpc(stranger).apidaze_ready(True, True), {})
        self.assertFalse(self.env['connect.apidaze.endpoint'].search([('ready_at', '!=', False)]))

    def test_a_sip_phone_has_nothing_to_say(self):
        self.seat.write({'approved': False})
        self.endpoint.write({'approved': True})
        self.assertEqual(self.rpc(self.user).apidaze_ready(True, True), {})
        self.assertFalse(self.endpoint.ready_at)

    def test_it_takes_no_seat_from_the_request(self):
        self.assertEqual(list(inspect.signature(type(self.env['connect.settings']).apidaze_ready).parameters),
                         ['self', 'mic', 'socket'])

    def seat_of(self, user):
        return browser_seat(self.config, user, CALLER)


@tagged('post_install', '-at_install')
class TestCheckForACall(LineCase):
    def finished(self):
        deck = self.Deck.create({'config_id': self.config.id, 'user_id': self.person.id})
        deck.action_continue()
        deck.write({'caller_number_id': self.number.id})
        deck.action_continue()
        deck.write({'sip_address': 'agent5073@sip.connect.invalid'})
        deck.action_continue()
        deck.action_finish()
        self.since(deck, timedelta(days=-1))
        return deck

    def since(self, deck, delta):
        """Move the time the call was asked for. A test runs in one transaction, so every row shares its start."""
        notes = dict(deck.step_notes, **{'try': {'since': fields.Datetime.to_string(fields.Datetime.now() + delta)}})
        deck._store({'step_notes': notes})

    def call(self, **values):
        number = self.number
        return self.env['connect.apidaze.inbound'].sudo().create(dict({
            'config_id': self.config.id, 'company_id': self.config.company_id.id, 'tool_id': self.tool.id,
            'number_id': number.id, 'sid': 'sid-%s' % uuid4().hex, 'ring_ref': 'ref-%s' % uuid4().hex,
            'deadline': fields.Datetime.now() + timedelta(seconds=60), 'state': 'closed'},
            **values))

    def checked(self, deck):
        deck.action_check_first_call()
        self.assertFalse(whole_numbers(deck.try_result + (deck.try_how or '')), deck.try_result)
        return deck.try_result

    def test_it_says_how_to_try_and_that_nothing_has_come(self):
        deck = self.finished()
        self.assertEqual(deck.try_how, words.TRY_HOW % {'number': last4(LISTED)})
        self.assertEqual(self.checked(deck), words.TRY_NOTHING % {'number': last4(LISTED)})
        self.assertEqual(self.fake.unexpected, [])

    def test_a_call_the_person_answered(self):
        deck = self.finished()
        row = self.call(rung_user_ids=[(6, 0, self.person.ids)], answered_user_id=self.person.id,
                        answered_at=fields.Datetime.now())
        when = fields.Datetime.context_timestamp(deck, row.answered_at).strftime('%H:%M')
        self.assertEqual(self.checked(deck), words.TRY_ANSWERED % {'name': 'Line', 'time': when})

    def test_a_call_that_rang_a_sip_phone_does_not_claim_nobody_answered(self):
        deck = self.finished()
        row = self.call(rung_user_ids=[(6, 0, self.person.ids)], ending='gone')
        when = fields.Datetime.context_timestamp(deck, row.create_date).strftime('%H:%M')
        self.assertEqual(self.checked(deck), words.TRY_REACHED_SIP % {'time': when})

    def test_a_call_still_ringing_says_so(self):
        deck = self.finished()
        self.call(state='open', rung_user_ids=[(6, 0, self.person.ids)])
        self.assertEqual(self.checked(deck), words.TRY_STILL_RINGING)

    def test_a_call_the_phone_service_did_not_confirm(self):
        deck = self.finished()
        self.call(state='closed', ending='refused')
        self.call(state='parked', rung_user_ids=[(6, 0, self.person.ids)])
        self.assertEqual(self.checked(deck), words.TRY_NOT_CONFIRMED)

    def test_a_call_the_stored_route_took_says_so(self):
        """A call Connect could not confirm, which the line's saved phones took, is neither nothing nor a ring."""
        deck = self.finished()
        row = self.call(state='closed', ending='stored', stored_at=fields.Datetime.now())
        when = fields.Datetime.context_timestamp(deck, row.create_date).strftime('%H:%M')
        self.assertEqual(self.checked(deck), words.TRY_STORED % {'time': when})

    def test_a_call_that_rang_someone_else_does_not_count(self):
        deck = self.finished()
        self.call(rung_user_ids=[(6, 0, self.admin.ids)], answered_user_id=self.admin.id,
                  answered_at=fields.Datetime.now())
        self.assertEqual(self.checked(deck), words.TRY_NOTHING % {'number': last4(LISTED)})

    def test_a_call_from_before_the_try_does_not_count(self):
        deck = self.finished()
        self.call(rung_user_ids=[(6, 0, self.person.ids)], answered_user_id=self.person.id,
                  answered_at=fields.Datetime.now())
        self.since(deck, timedelta(days=1))
        self.assertEqual(self.checked(deck), words.TRY_NOTHING % {'number': last4(LISTED)})

    def test_it_waits_for_the_person_to_be_added(self):
        deck = self.Deck.create({'config_id': self.config.id, 'user_id': self.person.id})
        deck.action_continue()
        deck.write({'caller_number_id': self.number.id})
        deck.action_continue()
        deck.write({'sip_address': 'agent5073@sip.connect.invalid'})
        deck.action_continue()
        self.assertFalse(deck.try_how)
        with self.assertRaises(UserError):
            deck.action_check_first_call()
