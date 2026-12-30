# -*- coding: utf-8 -*-
"""Requests that meet, start over or are killed during a sweep, each on a connection of its own."""
import threading
from contextlib import contextmanager
from functools import partial
from itertools import count
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from requests.exceptions import ReadTimeout

from odoo import SUPERUSER_ID, api
from odoo.orm.registry import DummyRLock, Registry
from odoo.service.model import retrying
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger

from odoo.addons.connect.tools.contact_contract import commitment

from .test_callout_battle import _mock_get_param, admit_every_contact


def conflict(record):
    """The database refuses the transaction of RECORD, as it does when another one was faster."""
    record.env.cr.execute("DO $$ BEGIN RAISE EXCEPTION 'conflict' USING ERRCODE = 'serialization_failure'; END $$")


class Killed(BaseException):
    """The worker ends here: nothing runs after it."""


@tagged('post_install', '-at_install')
class TestCalloutRace(TransactionCase):

    def setUp(self):
        super().setUp()
        # The test runner holds this lock, and each request reads the registry.
        self.startPatcher(patch.object(Registry, '_lock', DummyRLock()))
        self.tag = uuid4().hex
        self.dialled = []
        # The caller ID of each campaign still to remove.
        self.made = {}
        self.addCleanup(lambda: [self._remove(campaign) for campaign in list(self.made)])
        self.sids = count(1)
        # Called with what the carrier's reports of a call it has just accepted say of it.
        self.answered = None
        # What the carrier answers instead, in turn.
        self.faults = []
        self.together = threading.Barrier(2)
        # The do-not-call list keeps every row for good, so these requests only name the number.
        self.listed = set()
        self.stub = patch.object(
            type(self.env['connect.contact.revocation']), '_record_do_not_call',
            side_effect=lambda company, number, source: self.listed.add(number))
        self.startPatcher(self.stub)
        client = MagicMock()
        client.calls.create.side_effect = self._create
        Settings = type(self.env['connect.settings'])
        self.startPatcher(patch.object(Settings, 'get_client', return_value=client))
        self.startPatcher(patch.object(Settings, 'get_param', side_effect=_mock_get_param))
        self.startPatcher(patch.object(Settings, 'connect_reload_view'))
        gate = admit_every_contact(self.env)
        gate.start()
        self.addCleanup(gate.stop)

    def _create(self, to=None, status_callback='', **kwargs):
        """The carrier answers once both sweeps have reached it, or after a while."""
        self.dialled.append(to)
        sid = 'CA%s%d' % (self.tag, next(self.sids))
        if self.answered:
            named = {name: value for name, [value] in parse_qs(urlsplit(status_callback).query).items()}
            self.answered({'CallSid': sid, 'To': to, **named})
        if self.faults:
            raise self.faults.pop(0)
        try:
            self.together.wait(3)
        except threading.BrokenBarrierError:
            pass
        return MagicMock(sid=sid)

    def _campaign(self, contacts, **values):
        """A committed campaign. Returns its id."""
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            line = env['connect.twilio.outgoing_callerid'].create({
                'friendly_name': self.tag, 'number': '+15005550006', 'callerid_type': 'number'})
            campaign = env['connect.callout'].create({
                'name': self.tag, 'outgoing_callerid': line.id, 'contacts': [(0, 0, vals) for vals in contacts], **values})
            ids = campaign.id, line.id
        self.made[ids[0]] = ids[1]
        return ids[0]

    def _remove(self, campaign):
        line = self.made.pop(campaign)
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            env['connect.callout'].browse(campaign).unlink()
            env['connect.twilio.outgoing_callerid'].browse(line).unlink()

    def _together(self, *steps):
        """Run each step as a request of its own: committed, and started over on a conflict."""
        errors = []

        def request(step):
            # An unsaved transaction is dropped with its connection.
            try:
                with self.registry.cursor() as cr:
                    cr.execute("SET statement_timeout = '20s'")
                    env = api.Environment(cr, SUPERUSER_ID, {})
                    retrying(partial(step, env), env)
            except Killed:
                pass
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=request, args=(step,)) for step in steps]
        with mute_logger('odoo.sql_db'):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        self.assertFalse(errors)

    def _during_the_call(self, step_of, sweep):
        """Run SWEEP, and the step STEP_OF gives for its call before the sweep is committed."""
        requests = []

        def answered(call):
            request = threading.Thread(target=self._together, args=(step_of(call),))
            requests.append(request)
            request.start()

        self.answered = answered
        self._together(sweep)
        for request in requests:
            request.join(60)

    def _report(self, call):
        return lambda env: env['connect.callout'].on_callout_status({**call, 'CallStatus': 'completed'})

    def _run(self, campaign):
        return lambda env: env['connect.callout'].browse(campaign).run()

    def _numbers(self):
        return [number.lstrip('+') for number in self.dialled]

    @contextmanager
    def _read(self, campaign):
        with self.registry.cursor() as cr:
            yield api.Environment(cr, SUPERUSER_ID, {})['connect.callout'].browse(campaign)

    def test_two_calls_ending_together_dial_two_different_contacts(self):
        up = [{'phone_number': '+1555999010%d' % i, 'status': 'in-progress', 'in_call': True,
               'call_sid': 'CA%sup%d' % (self.tag, i), 'current_attempt': 1} for i in range(2)]
        due = [{'phone_number': '+1555999020%d' % i} for i in range(2)]
        self._campaign(up + due, status='running', max_concurrent_calls=2)
        self._together(*(self._report({'CallSid': contact['call_sid']}) for contact in up))
        self.assertEqual(sorted(self._numbers()), ['15559990200', '15559990201'])

    def test_a_report_that_arrives_before_the_call_is_saved_is_not_lost(self):
        campaign = self._campaign([{'phone_number': '+15559990200'}], status='paused')
        self._during_the_call(self._report, self._run(campaign))
        with self.registry.cursor() as cr:
            record = api.Environment(cr, SUPERUSER_ID, {})['connect.callout'].browse(campaign)
            self.assertEqual((record.contacts.status, record.contacts.in_call, record.status),
                             ('completed', False, 'done'))
        self.assertEqual(len(self.dialled), 1)

    def _press(self, call):
        return lambda env: env['connect.callout'].on_callout_action(
            {'To': '+15559990200', **call, 'Digits': '9'})

    def _assert_stopped_and_opted_out(self, campaign):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            record = env['connect.callout'].browse(campaign)
            contact = record.contacts.filtered(lambda c: c.phone_number == '+15559990200')
            self.assertEqual((record.status, contact.skip, contact.opt_out_pending), ('done', True, False))
        self.assertEqual(self.listed, {'+15559990200'})

    def test_a_stop_and_opt_out_key_during_a_sweep_is_not_lost(self):
        up = [{'phone_number': number, 'status': 'in-progress', 'in_call': True, 'call_sid': self.tag + number,
               'current_attempt': 1} for number in ('+15559990200', '+15559990201')]
        campaign = self._campaign(
            up + [{'phone_number': '+15559990202'}], status='running', max_concurrent_calls=2,
            choices=[(0, 0, {'choice_digits': '9', 'stop': True, 'opt_out': True})])
        self._during_the_call(lambda call: self._press({'CallSid': up[0]['call_sid']}), self._report({'CallSid': up[1]['call_sid']}))
        self.assertEqual(len(self.dialled), 1)
        self._assert_stopped_and_opted_out(campaign)

    def test_a_key_pressed_before_the_call_is_saved_is_not_lost(self):
        campaign = self._campaign(
            [{'phone_number': '+15559990200'}], status='paused',
            choices=[(0, 0, {'choice_digits': '9', 'stop': True, 'opt_out': True})])
        self._during_the_call(self._press, self._run(campaign))
        self.assertEqual(len(self.dialled), 1)
        self._assert_stopped_and_opted_out(campaign)

    def test_run_pressed_twice_dials_a_contact_once(self):
        campaign = self._campaign([{'phone_number': '+15559990200'}], status='paused')
        self._together(self._run(campaign), self._run(campaign))
        self.assertEqual(self._numbers(), ['15559990200'])

    def _two_due(self, **values):
        due = [{'phone_number': '+1555999020%d' % i} for i in range(2)]
        up = {'phone_number': '+15559990100', 'status': 'in-progress', 'in_call': True,
              'call_sid': self.tag, 'current_attempt': 1}
        return self._campaign([up, *due], status='running', max_concurrent_calls=3, **values)

    def _sweeps(self, campaign):
        """The two requests that start a sweep."""
        return {'run': self._run(campaign), 'report': self._report({'CallSid': self.tag})}

    def _test_each_sweep(self, check):
        for name in ('run', 'report'):
            with self.subTest(started_by=name):
                self.tag, self.dialled, self.faults = uuid4().hex, [], []
                campaign = self._two_due()
                try:
                    check(campaign, self._sweeps(campaign)[name])
                finally:
                    # The next campaign uses the caller ID's number again.
                    self._remove(campaign)

    def test_a_worker_killed_while_the_carrier_is_asked_makes_nobody_due_again(self):
        def check(campaign, sweep):
            self.faults = [Killed()]
            self._together(sweep)
            self._together(self._run(campaign))
            self.assertEqual(self._numbers(), ['15559990200', '15559990201'])
            with self._read(campaign) as record:
                self.assertEqual(record.contacts[1].status, 'unconfirmed')

        self._test_each_sweep(check)

    @mute_logger('odoo.sql_db', 'odoo.http', 'odoo.service.model')
    def test_a_conflict_after_an_unknown_outcome_calls_nobody_again(self):
        Callout = type(self.env['connect.callout'])
        note = Callout.create_log_message
        due = []

        def create_log_message(callout, message):
            note(callout, message)
            if due and 'did not say' in message:
                due.clear()
                conflict(callout)

        def check(campaign, sweep):
            self.faults = [ReadTimeout('timed out')]
            due.append(True)
            with patch.object(Callout, 'create_log_message', create_log_message), \
                    mute_logger('odoo.addons.connect_twilio.models.campaign_carrier'):
                self._together(sweep)
            self.assertFalse(due)
            self.assertEqual(self._numbers(), ['15559990200'])
            with self._read(campaign) as record:
                self.assertEqual((record.status, record.contacts[1].status, record.contacts[2].current_attempt),
                                 ('paused', 'unconfirmed', 0))

        self._test_each_sweep(check)

    @mute_logger('odoo.sql_db', 'odoo.http', 'odoo.service.model')
    def test_a_conflict_on_the_next_contact_calls_nobody_again(self):
        Callout = type(self.env['connect.callout'])
        choose = Callout.get_next_contact
        turns = []

        def get_next_contact(callout):
            turns.append(1)
            if len(turns) in (2, 3):
                conflict(callout)
            return choose(callout)

        def check(campaign, sweep):
            turns.clear()
            with patch.object(Callout, 'get_next_contact', get_next_contact):
                self._together(sweep)
            self.assertEqual(self._numbers(), ['15559990200', '15559990201'])

        self._test_each_sweep(check)

    def test_an_opt_out_during_a_sweep_is_on_the_do_not_call_list(self):
        self.stub.stop()
        number = '+15559990299'
        campaign = self._campaign([{'phone_number': number}], status='paused',
                                  choices=[(0, 0, {'choice_digits': '9', 'opt_out': True})])

        def rows():
            with self._read(campaign) as record:
                Revocation = record.env['connect.contact.revocation']
                return Revocation.search_count([
                    ('kind', '=', 'do_not_call'), ('source', '=', 'connect_callout'),
                    ('subject_commitment', '=', commitment(Revocation._commitment_key(), number))])

        before = rows()
        self._during_the_call(self._press, self._run(campaign))
        self.assertEqual(rows(), before + 1)
        with self._read(campaign) as record:
            self.assertEqual((record.contacts.skip, record.contacts.opt_out_pending), (True, False))
