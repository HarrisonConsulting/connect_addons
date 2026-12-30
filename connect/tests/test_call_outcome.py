"""A call's status, duration and answerer come from the leg that decides them."""
from unittest.mock import patch

from odoo.tests import tagged

from .common import ConnectTestCommon


@tagged('post_install', '-at_install')
class TestCallOutcome(ConnectTestCommon):

    def test_incomplete_root_keeps_ledger_without_business_side_effects(self):
        root = self._create_channel('incomplete-root', status='completed', duration=7)
        child = self._create_channel('incomplete-child', status='busy', parent_channel=root.id)
        calls = self.env['connect.call']
        with self.mock_connect_reload_view(), \
                patch.object(type(root), '_ready_for_registration', autospec=True,
                             side_effect=lambda leg: leg != root), \
                patch.object(type(calls), '_match_call_records') as match, \
                patch.object(type(calls), 'register_call') as register:
            calls.process_call_event(root)
            calls.process_call_event(child)
            self.assertTrue(root.call)
            self.assertEqual(root.call, child.call)
            self.assertEqual(root.call.duration, 7)
            match.assert_not_called()
            register.assert_not_called()

    def test_answered_leg_wins_over_canceled_sibling(self):
        agent = self._create_connect_user('outcome_answered', self.admin_user)
        parent = self._create_channel('ring-parent', status='completed')
        child = self._create_channel('answered', status='completed',
                                     parent_channel=parent.id, called_pbx_user=agent.id)
        canceled = self._create_channel('canceled', status='canceled', parent_channel=parent.id)
        with self.mock_connect_reload_view():
            for leg in (parent, child, canceled):
                self.env['connect.call'].process_call_event(leg)
        self.assertEqual(parent.call.status, 'completed')
        self.assertEqual(parent.call.answered_user, self.admin_user)

    def _ring_two(self, first, second):
        """Ring two people from one call and end their legs with these statuses."""
        parent = self._create_channel('group-parent', status='completed')
        legs = [parent]
        for user, status in ((self.admin_user, first), (self.basic_user, second)):
            phone = self._create_connect_user('group_' + user.login, user)
            legs.append(self._create_channel(
                'group-' + user.login, status=status, parent_channel=parent.id,
                called_user=user.id, called_pbx_user=phone.id))
        with self.mock_connect_reload_view():
            for leg in legs:
                self.env['connect.call'].process_call_event(leg)
        return parent.call

    def test_everyone_rung_is_kept_beside_the_one_who_answered(self):
        call = self._ring_two('canceled', 'completed')
        self.assertEqual(call.called_users, self.admin_user | self.basic_user)
        self.assertEqual(call.answered_user, self.basic_user)

    def test_everyone_rung_is_kept_when_nobody_answers(self):
        call = self._ring_two('no-answer', 'no-answer')
        self.assertEqual(call.called_users, self.admin_user | self.basic_user)
        self.assertFalse(call.answered_user)
        self.assertEqual(call.status, 'no-answer')

    def test_live_device_wins_over_a_failed_sibling(self):
        parent = self._create_channel('parallel-parent', status='in-progress')
        phone = self._create_channel('parallel-phone', status='ringing', parent_channel=parent.id)
        sibling = self._create_channel('parallel-sibling', status='busy', parent_channel=parent.id)
        with self.mock_connect_reload_view():
            for leg in (parent, phone, sibling):
                self.env['connect.call'].process_call_event(leg)
            self.assertEqual(parent.call.status, 'ringing')
            phone.status = 'in-progress'
            self.env['connect.call'].process_call_event(phone)
            self.env['connect.call'].process_call_event(sibling)
            self.assertEqual(parent.call.status, 'in-progress')
            phone.status = 'completed'
            self.env['connect.call'].process_call_event(phone)
            self.assertEqual(parent.call.status, 'completed')

    def test_parent_duration_and_late_child_after_disconnect(self):
        phone = self._create_channel('early-child', status='in-progress', duration=1)
        parent = self._create_channel('later-parent', status='completed', duration=32)
        phone.parent_channel = parent
        with self.mock_connect_reload_view():
            calls = self.env['connect.call']
            calls.process_call_event(parent)
            for status in ('ringing', 'in-progress', 'completed'):
                phone.status = status
                calls.process_call_event(phone)
                self.assertEqual(parent.call.status, 'completed')
                self.assertEqual(parent.call.duration, 32)
        self.assertEqual(phone.call, parent.call)

    def test_widget_identifies_current_recipient(self):
        call = self._create_call()
        call.called_users = self.admin_user | self.basic_user
        result = call.with_user(self.basic_user).sudo().get_widget_calls(
            [('id', '=', call.id)])
        self.assertEqual(result[0]['called_users'][0], self.basic_user.id)

    def test_analysis_recording_filter_and_contact_country(self):
        call = self._create_call()
        self.partner.country_id = self.env.ref('base.pl')
        call.partner = self.partner
        self.assertEqual(call.contact_country, self.partner.country_id)
        domain = [('id', '=', call.id), ('recording_ids', '!=', False)]
        self.assertFalse(call.search(domain))
        self.env['connect.recording'].create({'call': call.id})
        self.assertEqual(call.search(domain), call)

    def test_average_seconds_follows_duration(self):
        first = self._create_call(duration=125)
        second = self._create_call(duration=20)
        calls = first | second

        def totals():
            return calls._read_group([('id', 'in', calls.ids)], [], [
                '__count', 'duration:sum', 'average_seconds:avg'])
        self.assertEqual(totals(), [(2, 145, 72.5)])
        second.duration = 25
        self.assertEqual(totals(), [(2, 150, 75.0)])
