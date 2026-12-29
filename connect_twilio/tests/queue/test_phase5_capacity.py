# -*- coding: utf-8 -*-
"""Multi-channel capacity tests.

The per-(agent, channel) EXCLUDE constraint allows simultaneous open
reservations on different channels for the same agent.
"""

from datetime import timedelta

import psycopg2.errors

from odoo import fields
from odoo.tests import new_test_user, TransactionCase, tagged

from odoo.tools import mute_logger
from odoo.addons.connect.tests.queue.common import set_capacity


@tagged('post_install', '-at_install')
class TestPhase5Capacity(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'P5 Cap Domain',
            'subdomain': 'p5cap',
        })
        cls.user = cls.env['connect.user'].create({
            'user': new_test_user(cls.env, login='agent_' + 'p5cuser').id,
            'username': 'p5cuser',
            'domain': cls.domain.id,
            'sip_enabled': False,
            'client_enabled': True,
        })
        cls.agent = cls.env['connect.agent'].create({
            'connect_user_id': cls.user.id,
        })
        # Per-channel capacity rows.
        for chan, n in (('voice', 1), ('chat', 3), ('sms', 2), ('email', 5)):
            set_capacity(cls.env, cls.agent, chan, n)
        cls.voice_q = cls.env['connect.queue'].create(
            {'name': 'P5 Cap V', 'task_channel': 'voice'})
        cls.chat_q = cls.env['connect.queue'].create(
            {'name': 'P5 Cap C', 'task_channel': 'chat'})

    def _open_reservation(self, queue, sid, channel='voice'):
        now = fields.Datetime.now()
        task = self.env['connect.task'].sudo().create({
            'queue_id': queue.id,
            'caller_sid': sid,
        })
        # Force channel — `task_channel` is related from queue_id but
        # we want the test to be explicit.
        return self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id,
            'agent_id': self.agent.id,
            'offered_at': now,
            'timeout_at': now + timedelta(seconds=30),
        })

    def test_concurrent_voice_and_chat_allowed(self):
        """Per-(agent, channel) EXCLUDE: voice + chat reservations
        coexist for the same agent."""
        v = self._open_reservation(self.voice_q, 'CAP1', channel='voice')
        c = self._open_reservation(self.chat_q, 'CAP2', channel='chat')
        self.assertEqual(v.state, 'offered')
        self.assertEqual(c.state, 'offered')
        # Both alive — channels differ so EXCLUDE allows both.
        self.assertNotEqual(v.channel, c.channel)

    def test_two_open_voice_rejected(self):
        """An agent holds one open voice reservation at a time."""
        self._open_reservation(self.voice_q, 'CAP3', channel='voice')
        with mute_logger('odoo.sql_db'), self.assertRaises(psycopg2.errors.UniqueViolation):
            with self.cr.savepoint():
                self._open_reservation(
                    self.voice_q, 'CAP4', channel='voice')

    def test_dispatcher_capacity_check_per_channel(self):
        """_has_capacity respects per-channel max_concurrent."""
        Disp = self.env['connect.dispatcher']
        self.assertTrue(Disp._has_capacity(self.agent, 'chat'))
        self.assertTrue(Disp._has_capacity(self.agent, 'voice'))
        # Open one chat reservation; chat slots should still have room
        # since chat=3.
        self._open_reservation(self.chat_q, 'CAP5', channel='chat')
        self.assertTrue(Disp._has_capacity(self.agent, 'chat'))
