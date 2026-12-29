# -*- coding: utf-8 -*-
"""The outcome of a call, as the voicemail queue filters on it."""
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestCallResult(TransactionCase):

    def _result(self, **values):
        return self.env['connect.call'].create({
            'direction': 'incoming', 'caller': '+15005550009', 'called': '+15005550006', **values,
        }).call_result

    def test_each_outcome(self):
        agent = new_test_user(self.env, login='callresult', groups='base.group_user,connect.group_user')
        for expected, values in (
                ('answered', {'status': 'completed', 'answered_user': agent.id}),
                ('answered', {'status': 'completed', 'direction': 'outgoing'}),
                ('missed', {'status': 'no-answer'}),
                ('missed', {'status': 'completed'}),
                ('busy', {'status': 'busy'}),
                ('failed', {'status': 'failed'}),
                ('failed', {'status': 'canceled'}),
                ('voicemail', {'status': 'busy', 'voicemail_url': 'https://media.example.com/RE1'})):
            with self.subTest(expected=expected, **values):
                self.assertEqual(self._result(**values), expected)

    def test_the_outcome_follows_the_call(self):
        call = self.env['connect.call'].create({'direction': 'incoming', 'status': 'no-answer'})
        self.assertEqual(call.call_result, 'missed')
        call.write({'status': 'completed', 'answered_user': self.env.uid})
        self.assertEqual(call.call_result, 'answered')
