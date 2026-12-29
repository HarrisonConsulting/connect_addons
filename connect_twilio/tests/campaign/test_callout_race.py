# -*- coding: utf-8 -*-
"""Two sweeps of one campaign at the same moment, each on a connection of its own."""
import threading
from functools import partial
from itertools import count
from unittest.mock import MagicMock, patch
from uuid import uuid4

from odoo import SUPERUSER_ID, api
from odoo.orm.registry import DummyRLock, Registry
from odoo.service.model import retrying
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger

from .test_callout_battle import _mock_get_param, admit_every_contact


@tagged('post_install', '-at_install')
class TestCalloutRace(TransactionCase):

    def setUp(self):
        super().setUp()
        # The test runner holds this lock, and each request reads the registry.
        self.startPatcher(patch.object(Registry, '_lock', DummyRLock()))
        self.tag = uuid4().hex
        self.dialled = []
        self.sids = count(1)
        # Called with the reference of a call the carrier has just accepted.
        self.answered = None
        self.together = threading.Barrier(2)
        # The do-not-call list keeps every row for good, so these requests only name the number.
        self.listed = set()
        self.startPatcher(patch.object(
            type(self.env['connect.contact.revocation']), '_record_do_not_call',
            side_effect=lambda company, number, source: self.listed.add(number)))
        client = MagicMock()
        client.calls.create.side_effect = self._create
        Settings = type(self.env['connect.settings'])
        self.startPatcher(patch.object(Settings, 'get_client', return_value=client))
        self.startPatcher(patch.object(Settings, 'get_param', side_effect=_mock_get_param))
        self.startPatcher(patch.object(Settings, 'connect_reload_view'))
        gate = admit_every_contact(self.env)
        gate.start()
        self.addCleanup(gate.stop)

    def _create(self, to=None, **kwargs):
        """The carrier answers once both sweeps have reached it, or after a while."""
        self.dialled.append(to)
        sid = 'CA%s%d' % (self.tag, next(self.sids))
        if self.answered:
            self.answered(sid)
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
        self.addCleanup(self._remove, *ids)
        return ids[0]

    def _remove(self, campaign, line):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            env['connect.callout'].browse(campaign).unlink()
            env['connect.twilio.outgoing_callerid'].browse(line).unlink()

    def _together(self, *steps):
        """Run each step as a request of its own: committed, and started over on a conflict."""
        errors = []

        def request(step):
            try:
                with self.registry.cursor() as cr:
                    cr.execute("SET statement_timeout = '20s'")
                    env = api.Environment(cr, SUPERUSER_ID, {})
                    retrying(partial(step, env), env)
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

        def answered(sid):
            request = threading.Thread(target=self._together, args=(step_of(sid),))
            requests.append(request)
            request.start()

        self.answered = answered
        self._together(sweep)
        for request in requests:
            request.join(60)

    def _report(self, sid):
        return lambda env: env['connect.callout'].on_callout_status({'CallSid': sid, 'CallStatus': 'completed'})

    def test_two_calls_ending_together_dial_two_different_contacts(self):
        up = [{'phone_number': '+1555999010%d' % i, 'status': 'in-progress', 'in_call': True,
               'call_sid': 'CA%sup%d' % (self.tag, i), 'current_attempt': 1} for i in range(2)]
        due = [{'phone_number': '+1555999020%d' % i} for i in range(2)]
        self._campaign(up + due, status='running', max_concurrent_calls=2)
        self._together(*(self._report(contact['call_sid']) for contact in up))
        self.assertEqual(sorted(number.lstrip('+') for number in self.dialled), ['15559990200', '15559990201'])

    def test_a_report_that_arrives_before_the_call_is_saved_is_not_lost(self):
        campaign = self._campaign([{'phone_number': '+15559990200'}], status='paused')
        self._during_the_call(self._report, lambda env: env['connect.callout'].browse(campaign).run())
        with self.registry.cursor() as cr:
            record = api.Environment(cr, SUPERUSER_ID, {})['connect.callout'].browse(campaign)
            self.assertEqual((record.contacts.status, record.contacts.in_call, record.status),
                             ('completed', False, 'done'))
        self.assertEqual(len(self.dialled), 1)

    def _press(self, sid):
        return lambda env: env['connect.callout'].on_callout_action(
            {'CallSid': sid, 'To': '+15559990200', 'Digits': '9'})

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
        self._during_the_call(lambda sid: self._press(up[0]['call_sid']), self._report(up[1]['call_sid']))
        self.assertEqual(len(self.dialled), 1)
        self._assert_stopped_and_opted_out(campaign)

    def test_a_key_pressed_before_the_call_is_saved_is_not_lost(self):
        campaign = self._campaign(
            [{'phone_number': '+15559990200'}], status='paused',
            choices=[(0, 0, {'choice_digits': '9', 'stop': True, 'opt_out': True})])
        self._during_the_call(self._press, lambda env: env['connect.callout'].browse(campaign).run())
        self.assertEqual(len(self.dialled), 1)
        self._assert_stopped_and_opted_out(campaign)

    def test_run_pressed_twice_dials_a_contact_once(self):
        campaign = self._campaign([{'phone_number': '+15559990200'}], status='paused')

        def run(env):
            env['connect.callout'].browse(campaign).run()

        self._together(run, run)
        self.assertEqual([number.lstrip('+') for number in self.dialled], ['15559990200'])
