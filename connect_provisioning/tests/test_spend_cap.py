from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import FakeAdapter, ProvisioningCase, result


@tagged('post_install', '-at_install')
class TestSpendCap(ProvisioningCase):

    def _failure(self, **values):
        with self.adapters(voicetel=FakeAdapter()):
            request = self.make_order(**values)
            return request, request._cap_failure()

    def test_unset_cap_blocks(self):
        self.company.connect_provisioning_monthly_cap = 0
        request, failure = self._failure()
        self.assertIn('not set', failure)
        with self.adapters(voicetel=FakeAdapter()):
            request.action_review()
            self.assertIn('NR-05', request.finding_ids.filtered(lambda f: f.state == 'open').mapped('rule_code'))
            with self.assertRaises(UserError):
                request.with_user(self.manager).action_confirm()

    def test_over_the_limit_blocks(self):
        self.company.connect_provisioning_monthly_cap = 10
        _request, failure = self._failure(estimate=20.0)
        self.assertIn('over the 10.00 cap', failure)

    def test_within_the_limit_passes(self):
        _request, failure = self._failure(estimate=20.0)
        self.assertEqual(failure, '')

    def test_an_unstated_price_needs_an_estimate(self):
        request, failure = self._failure(estimate=0.0)
        self.assertEqual(request.price_stated_by, 'unknown')
        self.assertIn('Enter the expected charge', failure)

    def test_a_stated_price_is_the_basis(self):
        self.company.connect_provisioning_monthly_cap = 10
        with self.adapters(voicetel=FakeAdapter(quote=result(price=12.0, price_stated_by='carrier'))):
            request = self.make_order(estimate=0.0)
            request.action_review()
        self.assertEqual(request.price_quoted, 12.0)
        self.assertIn('over the 10.00 cap', request._cap_failure())

    def test_the_month_adds_up(self):
        """A confirmed request counts against the next one."""
        self.company.connect_provisioning_monthly_cap = 100
        with self.adapters(voicetel=FakeAdapter()):
            self.confirm(self.make_order(estimate=60.0))
            second = self.make_order(e164='+13125550188', estimate=50.0)
            self.assertIn('over the 100.00 cap', second._cap_failure())
            third = self.make_order(e164='+13125550177', estimate=40.0)
            self.assertEqual(third._cap_failure(), '')

    def test_a_request_does_not_count_against_itself(self):
        self.company.connect_provisioning_monthly_cap = 100
        with self.adapters(voicetel=FakeAdapter()):
            request = self.confirm(self.make_order(estimate=90.0))
            self.assertEqual(request._cap_failure(), '')

    def test_only_priced_actions_are_capped(self):
        self.company.connect_provisioning_monthly_cap = 0
        with self.adapters(voicetel=FakeAdapter()):
            assign = self.make_request(action='assign', line_kind='direct', e164='+13125550199')
        self.assertEqual(assign._cap_failure(), '')

    def test_a_charge_the_carrier_states_on_a_release_counts_toward_the_month(self):
        self.company.connect_provisioning_monthly_cap = 100
        with self.adapters(voicetel=FakeAdapter()):
            self.make_request(
                action='release', e164='+13125550177', state='done', approved_at=fields.Datetime.now(),
                price_charged=70.0)
            order = self.make_order(estimate=40.0)
            self.assertIn('over the 100.00 cap', order._cap_failure())

    def test_a_non_dollar_company_is_refused(self):
        euro = self.env.ref('base.EUR')
        euro.active = True
        self.env.cr.execute('UPDATE res_company SET currency_id = %s WHERE id = %s', [euro.id, self.company.id])
        self.company.invalidate_recordset(['currency_id'])
        _request, failure = self._failure()
        self.assertIn('not US dollars', failure)

    def test_the_cap_is_checked_again_at_submit(self):
        """A cap lowered after confirm sends the request back to review and nothing is sent."""
        self.company.connect_provisioning_monthly_cap = 100
        fake = FakeAdapter(execute=result(carrier_ref='ord-1'))
        with self.adapters(voicetel=fake):
            request = self.confirm(self.make_order(estimate=60.0))
            self.company.connect_provisioning_monthly_cap = 50
            self.run_submit()
        self.assertEqual(request.state, 'review')
        self.assertEqual(request.error_code, 'sent_back')
        self.assertIn('NR-05', request.error_detail)
        self.assertEqual(fake.calls_of('execute'), [])
