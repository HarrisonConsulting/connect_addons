# -*- coding: utf-8 -*-
"""The queue-agent filters return what their names promise."""
from odoo.tests import TransactionCase, tagged
from odoo.fields import Domain


@tagged('post_install', '-at_install')
class TestCallFilters(TransactionCase):

    def setUp(self):
        super().setUp()
        Call = self.env['connect.call']
        self.parent = Call.create({'sid': 'CAparentfilter01', 'direction': 'inbound'})
        self.child = Call.create({
            'sid': 'CAchildfilter001', 'direction': 'outbound',
            'parent_call': self.parent.id})
        action = self.env.ref('connect.action_connect_call')
        self.base = Domain(action.domain and eval(action.domain) or [])

    def _search(self, domain):
        return self.env['connect.call'].search(
            Domain.AND([self.base, domain, [('id', 'in', (self.parent | self.child).ids)]]))

    def test_customer_calls_only_returns_the_customer_call(self):
        self.assertEqual(self._search([('parent_call', '=', False)]), self.parent)

    def test_queue_agent_calls_returns_the_agent_leg(self):
        self.assertEqual(self._search([('parent_call', '!=', False)]), self.child)

    def test_default_view_hides_agent_legs_by_filter_not_by_action_domain(self):
        action = self.env.ref('connect.action_connect_call')
        self.assertFalse(action.domain)
        self.assertIn('search_default_hide_agent_calls', action.context)

    def test_the_two_filters_sit_in_separate_groups(self):
        """A separator between them keeps Odoo from ORing the two filters."""
        arch = self.env['connect.call'].get_view(
            self.env.ref('connect.connect_call_search').id, 'search')['arch']
        self.assertRegex(
            arch, r'name="hide_agent_calls"[^>]*/>\s*<separator/>\s*<filter[^>]*name="show_agent_calls"')
