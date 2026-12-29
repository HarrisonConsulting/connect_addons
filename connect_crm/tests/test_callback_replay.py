# -*- coding: utf-8 -*-
"""A call status callback that meets a concurrent write while it places the lead."""
from random import randrange
from uuid import uuid4

from odoo.service.model import retrying
from odoo.tests import tagged

from odoo.addons.connect.tests.common_race import RaceCase

ACCOUNT = 'AC' + 'a' * 32


@tagged('post_install', '-at_install')
class TestLeadReplay(RaceCase):

    PARAMS = {'account_sid': ACCOUNT, 'twilio_region': 'us1', 'fetch_call_prices': False,
              'auto_create_leads_for_in_calls': True, 'auto_create_leads_for_in_answered_calls': True,
              'auto_create_leads_for_in_missed_calls': True, 'auto_create_leads_type': 'lead'}

    def setUp(self):
        super().setUp()
        self.leg = 'CA' + uuid4().hex
        self.caller = '+1312555%04d' % randrange(10000)
        with self.committed() as env:
            self.call_id = env['connect.call'].create(dict(self.call_values(), caller=self.caller)).id
            env['connect.channel'].create({
                'call': self.call_id, 'sid': self.leg, 'status': 'in-progress',
                'technical_direction': 'inbound', 'twilio_account_sid': ACCOUNT})

    def our_sids(self):
        return [self.leg]

    def _remove(self):
        with self.committed() as env:
            env['crm.lead'].search([('phone', '=', self.caller)]).unlink()
        super()._remove()

    def _call_status(self, env):
        env['connect.call'].on_call_status({
            'AccountSid': ACCOUNT, 'CallSid': self.leg, 'Caller': self.caller, 'Called': '+15550101',
            'To': '+15550101', 'Direction': 'inbound', 'CallStatus': 'completed', 'CallDuration': '23'})

    def _replayed_after_a_conflict_in(self, model, method):
        with self.job() as env, self.refused_once(model, method) as runs:
            retrying(lambda: self._call_status(env), env)
        self.assertEqual(len(runs), 2)
        with self.committed() as env:
            call = env['connect.call'].browse(self.call_id)
            self.assertEqual(call.status, 'completed')
            leads = env['crm.lead'].search([('phone', '=', self.caller)])
            self.assertEqual(len(leads), 1)
            self.assertEqual(call.lead, leads)

    def test_a_conflict_after_the_lead_is_created_leaves_one_lead(self):
        self._replayed_after_a_conflict_in('connect.call', '_auto_create_lead')

    def test_a_conflict_while_the_lead_is_searched_is_replayed(self):
        self._replayed_after_a_conflict_in('crm.lead', 'get_lead_by_number')


@tagged('post_install', '-at_install')
class TestLeadReplayAlone(TestLeadReplay):

    ALONE = True
    allow_inherited_tests_method = True
