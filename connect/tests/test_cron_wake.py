# -*- coding: utf-8 -*-
"""Connect crons run when their work arrives."""

from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase, tagged

from ..tools.cron import wake_cron


@tagged('post_install', '-at_install')
class TestCronWake(TransactionCase):

    def _cron(self, xmlid):
        cron = self.env.ref(xmlid).sudo()
        cron.active = True
        return cron

    def _triggers(self, xmlid):
        return self.env['ir.cron.trigger'].sudo().search(
            [('cron_id', '=', self._cron(xmlid).id)], order='id')

    def _new_triggers(self, xmlid, before):
        return self._triggers(xmlid) - before

    def test_wake_schedules_now_or_at_a_time(self):
        xmlid = 'connect.cron_redact_recordings'
        before = self._triggers(xmlid)
        later = fields.Datetime.now() + timedelta(hours=1)
        wake_cron(self.env, xmlid)
        wake_cron(self.env, xmlid, later)
        new = self._new_triggers(xmlid, before)
        self.assertEqual(len(new), 2)
        self.assertEqual(new[1].call_at, later)

    def test_wake_of_an_unknown_cron_does_nothing(self):
        wake_cron(self.env, 'connect.no_such_cron')
