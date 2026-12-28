# -*- coding: utf-8 -*-
"""The other party of a softphone leg, read from real ledger rows."""

from unittest.mock import patch
from uuid import uuid4

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestSoftphoneOtherLeg(TransactionCase):

    def setUp(self):
        super().setUp()
        self.Channel = self.env['connect.channel']
        self.agent = new_test_user(
            self.env, login='other-leg-%s' % uuid4().hex, groups='base.group_user,connect.group_user')
        self.call = self.env['connect.call'].create({'status': 'in-progress', 'direction': 'incoming'})

    def _leg(self, **values):
        values = dict({'call': self.call.id, 'status': 'in-progress', 'sid': 'CA' + uuid4().hex}, **values)
        return self.Channel.create(values)

    def test_inbound_child_resolves_to_the_caller_leg(self):
        caller = self._leg()
        agent = self._leg(parent_channel=caller.id, called_user=self.agent.id)
        self.assertEqual(agent._softphone_other_leg(), caller)

    def test_outbound_parent_resolves_to_its_one_live_child(self):
        agent = self._leg(caller_user=self.agent.id)
        callee = self._leg(parent_channel=agent.id)
        self.assertEqual(agent._softphone_other_leg(), callee)

    def test_queue_leg_resolves_by_parent_sid(self):
        caller = self._leg()
        agent = self.Channel.create({
            'sid': 'CA' + uuid4().hex, 'status': 'in-progress', 'parent_sid': caller.sid,
            'called_user': self.agent.id})
        self.assertEqual(agent._softphone_other_leg(), caller)

    def test_ended_legs_are_ignored(self):
        caller = self._leg()
        agent = self._leg(called_user=self.agent.id)
        self._leg(status='completed')
        self.assertEqual(agent._softphone_other_leg(), caller)

    def test_two_live_siblings_name_nobody(self):
        agent = self._leg(called_user=self.agent.id)
        self._leg()
        self._leg()
        self.assertFalse(agent._softphone_other_leg())
        with self.assertRaises(UserError):
            agent._softphone_other_leg_ref('nope')

    def test_the_provider_hook_receives_the_ledger_leg(self):
        caller = self._leg()
        agent = self._leg(parent_channel=caller.id)
        with patch.object(type(self.Channel), '_softphone_other_leg_ref_fake',
                          lambda model, leg: 'HOOK-%s' % leg.sid, create=True):
            self.assertEqual(agent._softphone_other_leg_ref('fake'), 'HOOK-%s' % caller.sid)

    def test_another_users_leg_is_refused(self):
        leg = self._leg(called_user=self.agent.id)
        other = new_test_user(
            self.env, login='other-leg-%s' % uuid4().hex, groups='base.group_user,connect.group_user')
        with self.assertRaises(AccessError):
            self.Channel.with_user(other)._softphone_recording_channel({'channel_sid': leg.sid})
