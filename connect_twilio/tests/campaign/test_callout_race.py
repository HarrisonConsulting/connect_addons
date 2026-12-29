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
        reports = []

        def answered(sid):
            report = threading.Thread(target=self._together, args=(self._report(sid),))
            reports.append(report)
            report.start()

        self.answered = answered
        self._together(lambda env: env['connect.callout'].browse(campaign).run())
        for report in reports:
            report.join(60)
        with self.registry.cursor() as cr:
            record = api.Environment(cr, SUPERUSER_ID, {})['connect.callout'].browse(campaign)
            self.assertEqual((record.contacts.status, record.contacts.in_call, record.status),
                             ('completed', False, 'done'))
        self.assertEqual(len(self.dialled), 1)

    def test_run_pressed_twice_dials_a_contact_once(self):
        campaign = self._campaign([{'phone_number': '+15559990200'}], status='paused')

        def run(env):
            env['connect.callout'].browse(campaign).run()

        self._together(run, run)
        self.assertEqual([number.lstrip('+') for number in self.dialled], ['15559990200'])
