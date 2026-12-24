from datetime import timedelta

from odoo import fields
from odoo.tests import tagged

from odoo.addons.connect_provisioning.tools import timing

from .common import E164, FakeAdapter, ProvisioningCase, result


@tagged('post_install', '-at_install')
class TestStatusPoll(ProvisioningCase):

    def _past(self):
        return fields.Datetime.now() - timedelta(hours=1)

    def _waiting(self, action, brand=None, campaign=None, ref='C1', **values):
        vals = dict(
            carrier='voicetel', action=action, state='waiting', carrier_ref=ref, next_poll_at=self._past(),
            brand_id=(brand or campaign.brand_id).id)
        if campaign:
            vals['campaign_id'] = campaign.id
        vals.update(values)
        return self.make_request(**vals)

    def test_the_delay_doubles_to_a_day(self):
        self.assertEqual(
            [timing.poll_delay(n) for n in range(7)],
            [timedelta(hours=h) for h in (1, 2, 4, 8, 16, 24, 24)])

    def test_a_waiting_request_backs_off_between_polls(self):
        fake = FakeAdapter(
            execute=result(final=False, carrier_ref='ord-1'), status=result(final=False, carrier_ref='ord-1'))
        with self.adapters(voicetel=fake):
            request = self.confirm(self.make_order())
            self.run_submit()
            now = fields.Datetime.now()
            self.assertEqual(request.state, 'waiting')
            self.assertEqual(request.poll_count, 0)
            self.assertAlmostEqual((request.next_poll_at - now).total_seconds(), 3600, delta=120)

            self.Request._cron_poll()
            self.assertEqual(fake.calls_of('status'), [])

            for expected_hours in (2, 4, 8, 16, 24, 24):
                request.next_poll_at = self._past()
                self.Request._cron_poll()
                now = fields.Datetime.now()
                self.assertAlmostEqual(
                    (request.next_poll_at - now).total_seconds(), expected_hours * 3600, delta=120)
            self.assertEqual(request.poll_count, 6)
            self.assertEqual(len(fake.calls_of('status')), 6)
            self.assertEqual(request.state, 'waiting')

    def test_a_final_answer_finishes_the_request_and_asks_the_requester(self):
        fake = FakeAdapter(
            execute=result(final=False, carrier_ref='ord-1'),
            status=result(final=True, carrier_ref='ord-1', detail='The carrier finished.'))
        with self.adapters(voicetel=fake):
            request = self.Request.with_user(self.user).create({
                'company_id': self.company.id, 'carrier': 'voicetel', 'action': 'order', 'e164': E164,
                'payload': {'numbers': [E164], 'route': 'voiceml'}, 'price_estimate': 2.0})
            self.confirm(request)
            self.run_submit()
            request.sudo().next_poll_at = self._past()
            self.Request._cron_poll()
        self.assertEqual(request.state, 'done')
        self.assertTrue(request.done_at)
        self.assertEqual(request.sudo().activity_ids.user_id, self.user)
        self.assertEqual(len(fake.calls_of('execute')), 1)

    def test_a_refused_status_fails_the_request(self):
        fake = FakeAdapter(
            execute=result(final=False, carrier_ref='ord-1'),
            status=result(ok=False, error_code='INVALID_ID', detail='The carrier does not know this id.'))
        with self.adapters(voicetel=fake):
            request = self.confirm(self.make_order())
            self.run_submit()
            request.next_poll_at = self._past()
            self.Request._cron_poll()
        self.assertEqual((request.state, request.error_code), ('failed', 'INVALID_ID'))

    def test_a_transient_status_failure_keeps_waiting(self):
        fake = FakeAdapter(
            execute=result(final=False, carrier_ref='ord-1'),
            status=result(ok=False, retryable=True, error_code='busy', detail='Try later.'))
        with self.adapters(voicetel=fake):
            request = self.confirm(self.make_order())
            self.run_submit()
            request.next_poll_at = self._past()
            self.Request._cron_poll()
        self.assertEqual(request.state, 'waiting')
        self.assertEqual(request.poll_count, 1)

    def test_a_poll_error_is_not_fatal(self):
        fake = FakeAdapter(execute=result(final=False, carrier_ref='ord-1'), status=RuntimeError('timeout'))
        with self.adapters(voicetel=fake):
            request = self.confirm(self.make_order())
            self.run_submit()
            request.next_poll_at = self._past()
            self.Request._cron_poll()
        self.assertEqual((request.state, request.poll_count), ('waiting', 1))

    def test_brand_registry_states_are_written_and_the_brand_polled_to_verified(self):
        fake = FakeAdapter(
            execute=result(final=False, state='submitted', carrier_ref='B1', data={'brand_id': 'B1'}),
            status=[result(final=False, state='submitted', carrier_ref='B1'),
                    result(final=True, state='verified', carrier_ref='B1', detail='The brand is verified.')])
        with self.adapters(voicetel=fake), self.pages(self.site_pages()):
            brand = self.make_brand(registry_state='draft', registration_route='voicetel_csp', attest_csp_of_record=True)
            request = self.make_request(action='brand_submit', brand_id=brand.id, price_estimate=5.0)
            self.confirm(request)
            self.run_submit()
            self.assertEqual(request.state, 'waiting')
            self.assertEqual((brand.registry_state, brand.registry_brand_id), ('submitted', 'B1'))
            request.next_poll_at = self._past()
            self.Request._cron_poll()
            self.assertEqual((request.state, brand.registry_state), ('waiting', 'submitted'))
            request.next_poll_at = self._past()
            self.Request._cron_poll()
        self.assertEqual(request.state, 'done')
        self.assertEqual(brand.registry_state, 'verified')
        self.assertEqual(brand.registry_detail, 'The brand is verified.')
        self.assertEqual(len(fake.calls_of('execute')), 1)

    def test_voicetel_campaigns_are_polled_in_one_batch(self):
        brand = self.make_brand()
        first = self.make_campaign(brand, carrier='voicetel')
        second = self.make_campaign(brand, carrier='voicetel')
        fake = FakeAdapter(status_many={
            'C1': result(final=False, state='in_review', carrier_ref='C1', detail='Waiting for review.'),
            'C2': result(final=True, state='approved', carrier_ref='C2', detail='Approved.')})
        with self.adapters(voicetel=fake):
            one = self._waiting('campaign_submit', campaign=first, ref='C1')
            two = self._waiting('campaign_submit', campaign=second, ref='C2')
            self.Request._cron_poll()
        self.assertEqual(fake.calls_of('status'), [])
        self.assertEqual(len(fake.calls_of('status_many')), 1)
        self.assertEqual(fake.calls_of('status_many')[0][1:], ('campaign_submit', ['C1', 'C2']))
        self.assertEqual((one.state, first.registry_state), ('waiting', 'in_review'))
        self.assertEqual((two.state, second.registry_state), ('done', 'approved'))

    def test_a_rejection_counts_a_decline_and_keeps_the_reason(self):
        campaign = self.make_campaign(self.make_brand(), carrier='voicetel')
        fake = FakeAdapter(status_many={
            'C1': result(final=True, state='rejected', carrier_ref='C1', detail='Sample 1 lacks the brand.')})
        with self.adapters(voicetel=fake):
            self._waiting('campaign_submit', campaign=campaign)
            self.Request._cron_poll()
        self.assertEqual(campaign.registry_state, 'rejected')
        self.assertEqual(campaign.decline_count, 1)
        self.assertIn('Sample 1 lacks the brand.', campaign.decline_reasons)

    def test_every_campaign_state_is_stored_and_unknown_words_are_ignored(self):
        campaign = self.make_campaign(self.make_brand(), carrier='voicetel')
        for state in ('in_review', 'approved', 'suspended', 'expired', 'deactivated'):
            fake = FakeAdapter(status_many={'C1': result(final=False, state=state, carrier_ref='C1')})
            with self.adapters(voicetel=fake):
                request = self._waiting('campaign_submit', campaign=campaign)
                self.Request._cron_poll()
            self.assertEqual(campaign.registry_state, state)
            request.unlink() if request.state == 'draft' else request.write({'state': 'cancelled'})
        fake = FakeAdapter(status_many={'C1': result(final=False, state='CAMPAIGN_DCA_COMPLETE', carrier_ref='C1')})
        with self.adapters(voicetel=fake):
            self._waiting('campaign_submit', campaign=campaign)
            self.Request._cron_poll()
        self.assertEqual(campaign.registry_state, 'deactivated')

    def test_a_waiting_request_without_a_carrier_id_is_not_left_waiting(self):
        fake = FakeAdapter()
        with self.adapters(voicetel=fake):
            request = self.make_order(state='waiting', next_poll_at=self._past())
            self.Request._cron_poll()
        self.assertEqual((request.state, request.error_code), ('failed', 'outcome_unknown'))
        self.assertEqual(fake.calls_of('status'), [])

    def test_the_stale_and_poll_crons_are_scheduled(self):
        for xmlid, minutes in (('ir_cron_submit', 5), ('ir_cron_poll', 30), ('ir_cron_stale', 15)):
            cron = self.env.ref('connect_provisioning.%s' % xmlid)
            self.assertEqual((cron.interval_type, cron.interval_number), ('minutes', minutes), xmlid)
