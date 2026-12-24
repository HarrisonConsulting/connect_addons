from datetime import timedelta

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import E164, FakeAdapter, ProvisioningCase, result


@tagged('post_install', '-at_install')
class TestRequestLifecycle(ProvisioningCase):

    def test_draft_to_done_with_one_execute(self):
        """draft, review, queued, in flight, done, and exactly one carrier call for the key."""
        fake = FakeAdapter(execute=result(
            carrier_ref='ord-1', price=1.5, price_stated_by='carrier', detail='Ordered.', data={'e164': E164}))
        with self.adapters(voicetel=fake):
            request = self.make_order()
            self.assertEqual(request.state, 'draft')
            request.action_review()
            self.assertEqual(request.state, 'review')
            self.assertEqual(request.payload_frozen, {'numbers': [E164], 'route': 'voiceml'})
            self.assertEqual(len(fake.calls_of('quote')), 1)
            self.confirm(request)
            self.assertEqual(request.state, 'queued')
            self.assertEqual(request.approved_by, self.manager)
            self.assertTrue(request.request_key)
            self.run_submit()
            self.assertEqual(request.state, 'done')
            self.assertEqual(request.price_charged, 1.5)
            self.assertEqual(request.carrier_ref, 'ord-1')
            self.run_submit()
        executed = fake.calls_of('execute')
        self.assertEqual(len(executed), 1)
        self.assertEqual(executed[0][3], request.request_key)

    def test_in_flight_is_committed_before_the_call(self):
        """The row says in_flight while the adapter runs."""
        seen = []

        def execute(company_id, action, payload, key):
            seen.append(self.Request.search([('request_key', '=', key)]).state)
            return result(carrier_ref='ord-1')
        with self.adapters(voicetel=FakeAdapter(execute=execute)):
            request = self.confirm(self.make_order())
            self.run_submit()
        self.assertEqual(seen, ['in_flight'])
        self.assertEqual(request.state, 'done')

    def test_user_cannot_confirm(self):
        with self.adapters(voicetel=FakeAdapter()):
            request = self.make_order()
            request.action_review()
            with self.assertRaises(AccessError):
                request.with_user(self.user).action_confirm()

    def test_confirm_needs_a_review(self):
        with self.adapters(voicetel=FakeAdapter()):
            request = self.make_order()
            with self.assertRaises(UserError):
                request.with_user(self.manager).action_confirm()

    def test_second_confirm_of_the_same_payload_is_refused(self):
        """The payload fingerprint keeps one order from being open twice."""
        with self.adapters(voicetel=FakeAdapter()):
            first = self.confirm(self.make_order())
            second = self.make_order()
            second.action_review()
            with self.assertRaises(UserError):
                second.with_user(self.manager).action_confirm()
        self.assertEqual(first.state, 'queued')
        self.assertEqual(second.state, 'review')

    def test_a_block_finding_refuses_confirm(self):
        """A toll-free order is blocked and a manager cannot accept a block."""
        with self.adapters(voicetel=FakeAdapter()):
            request = self.make_order(e164='+18005550100')
            request.action_review()
            blocks = request.finding_ids.filtered(lambda f: f.state == 'open' and f.severity == 'block')
            self.assertEqual(blocks.mapped('rule_code'), ['NR-04'])
            with self.assertRaises(UserError):
                request.with_user(self.manager).action_confirm()
            with self.assertRaises(UserError):
                blocks.with_user(self.manager)._accept('Please')

    def test_retryable_failure_gets_a_new_key(self):
        fake = FakeAdapter(execute=[
            result(ok=False, retryable=True, error_code='insufficient_balance', detail='The balance is short.'),
            result(carrier_ref='ord-2')])
        with self.adapters(voicetel=fake):
            request = self.confirm(self.make_order())
            first_key = request.request_key
            self.run_submit()
            self.assertEqual(request.state, 'failed')
            self.assertEqual(request.error_code, 'insufficient_balance')
            self.assertTrue(request.retryable)
            request.with_user(self.manager).action_retry()
            self.assertEqual(request.state, 'queued')
            self.assertEqual(request.attempt, 2)
            self.assertNotEqual(request.request_key, first_key)
            self.run_submit()
        self.assertEqual(request.state, 'done')
        self.assertEqual(len({call[3] for call in fake.calls_of('execute')}), 2)

    def test_unknown_outcome_of_an_idempotent_action_keeps_its_key(self):
        """VoiceTel replays an order key, so the retry sends the same key."""
        fake = FakeAdapter(execute=[RuntimeError('connection reset'), result(carrier_ref='ord-1')])
        with self.adapters(voicetel=fake):
            request = self.confirm(self.make_order())
            key = request.request_key
            self.run_submit()
            self.assertEqual(request.state, 'failed')
            self.assertEqual(request.error_code, 'outcome_unknown')
            request.with_user(self.manager).action_retry()
            self.assertEqual(request.request_key, key)
            self.assertEqual(request.attempt, 1)
            self.run_submit()
        self.assertEqual(request.state, 'done')
        self.assertEqual({call[3] for call in fake.calls_of('execute')}, {key})

    def test_unknown_outcome_of_a_non_idempotent_action_is_refused(self):
        with self.adapters(voicetel=FakeAdapter()):
            brand = self.make_brand()
            request = self.make_request(action='brand_submit', brand_id=brand.id, price_estimate=5.0)
            request.write({'state': 'failed', 'error_code': 'outcome_unknown'})
            with self.assertRaises(UserError):
                request.with_user(self.manager).action_retry()

    def test_an_unknown_outcome_is_not_replayed_after_the_carrier_window(self):
        """After 24 hours the carrier treats the same key as a new order, so a retry could charge twice."""
        fake = FakeAdapter(execute=[RuntimeError('connection reset'), result(carrier_ref='ord-1')])
        with self.adapters(voicetel=fake):
            request = self.confirm(self.make_order())
            self.run_submit()
            self.assertEqual(request.error_code, 'outcome_unknown')
            request.submitted_at = fields.Datetime.now() - timedelta(hours=25)
            with self.assertRaises(UserError):
                request.with_user(self.manager).action_retry()
            self.assertEqual(request.state, 'failed')
            request.submitted_at = fields.Datetime.now() - timedelta(hours=23)
            request.with_user(self.manager).action_retry()
        self.assertEqual(request.state, 'queued')
        self.assertEqual(len(fake.calls_of('execute')), 1)

    def test_a_user_cannot_queue_a_request_that_no_manager_confirmed(self):
        fake = FakeAdapter()
        with self.adapters(voicetel=fake):
            request = self.Request.with_user(self.user).create({
                'company_id': self.company.id, 'carrier': 'voicetel', 'action': 'order', 'e164': E164,
                'state': 'queued', 'payload': {'numbers': [E164]}, 'payload_frozen': {'numbers': [E164]},
                'price_estimate': 0.01, 'request_key': 'forged', 'approved_by': self.user.id})
            self.assertEqual(request.state, 'draft')
            self.assertFalse(request.payload_frozen or request.request_key or request.approved_by)
            for field, value in (('state', 'queued'), ('payload_frozen', {'numbers': [E164]}),
                                 ('price_quoted', 0.01), ('request_key', 'forged'), ('approved_by', self.user.id),
                                 ('carrier_ref', 'x'), ('attempt', 2)):
                with self.subTest(field=field), self.assertRaises(AccessError):
                    request.with_user(self.user).write({field: value})
            self.run_submit()
        self.assertEqual(request.state, 'draft')
        self.assertEqual(fake.calls_of('execute'), [])

    def test_the_expected_charge_of_a_confirmed_request_does_not_change(self):
        with self.adapters(voicetel=FakeAdapter()):
            request = self.confirm(self.make_order())
            with self.assertRaises(AccessError):
                request.with_user(self.manager).write({'price_estimate': 0.01})

    def test_a_user_cannot_forge_the_registry_answer(self):
        brand = self.make_brand(registry_state='draft')
        campaign = self.make_campaign(brand)
        with self.assertRaises(AccessError):
            brand.with_user(self.user).write({'registry_state': 'vetted_verified'})
        with self.assertRaises(AccessError):
            campaign.with_user(self.user).write({'registry_state': 'approved', 'registry_campaign_id': 'C1'})
        with self.assertRaises(AccessError):
            campaign.with_user(self.manager).write({'decline_count': 0})
        created = self.env['connect.provisioning.brand'].with_user(self.user).create({
            'company_name': 'Acme', 'brand_name': 'Acme', 'ein': '98-7654321',
            'registry_state': 'vetted_verified', 'registry_brand_id': 'B9'})
        self.assertEqual((created.registry_state, created.registry_brand_id), ('draft', False))
        self.assertEqual((brand.registry_state, campaign.registry_state), ('draft', 'draft'))

    def test_a_user_cannot_record_a_portal_result(self):
        with self.adapters(textable=FakeAdapter()):
            brand = self.make_brand(registry_state='draft')
            packet = self.make_request(
                carrier='textable', action='packet', brand_id=brand.id, state='waiting',
                payload_frozen={'kind': 'brand_campaign'})
            with self.assertRaises(AccessError):
                packet.with_user(self.user)._record_manual_result({'registry_state': 'vetted_verified'}, {}, False, '')
        self.assertEqual(brand.registry_state, 'draft')

    def test_a_plain_failure_is_not_retried(self):
        with self.adapters(voicetel=FakeAdapter(execute=result(ok=False, error_code='rejected', detail='No.'))):
            request = self.confirm(self.make_order())
            self.run_submit()
            self.assertEqual(request.state, 'failed')
            with self.assertRaises(UserError):
                request.with_user(self.manager).action_retry()

    def test_stale_in_flight_becomes_outcome_unknown(self):
        with self.adapters(voicetel=FakeAdapter()):
            request = self.make_order()
            request.write({'state': 'in_flight', 'submitted_at': fields.Datetime.now() - timedelta(minutes=45)})
            fresh = self.make_order(e164='+13125550188')
            fresh.write({'state': 'in_flight', 'submitted_at': fields.Datetime.now() - timedelta(minutes=5)})
            self.Request._cron_stale()
        self.assertEqual(request.state, 'failed')
        self.assertEqual(request.error_code, 'outcome_unknown')
        self.assertEqual(fresh.state, 'in_flight')

    def test_cancel(self):
        with self.adapters(voicetel=FakeAdapter()):
            draft = self.make_order()
            draft.action_cancel()
            self.assertEqual(draft.state, 'cancelled')
            queued = self.confirm(self.make_order(e164='+13125550188'))
            queued.with_user(self.manager).action_cancel()
            self.assertEqual(queued.state, 'cancelled')
            self.run_submit()
        self.assertEqual(queued.state, 'cancelled')

    def test_a_reviewed_payload_does_not_change(self):
        with self.adapters(voicetel=FakeAdapter()):
            request = self.make_order()
            request.action_review()
            with self.assertRaises(UserError):
                request.with_user(self.manager).write({'payload': {'numbers': ['+13125550100']}})

    def test_a_plan_waits_for_its_earlier_step(self):
        """The assign step queues with the order but runs only after the order is done."""
        fake = FakeAdapter(execute=result(carrier_ref='ord-1'))
        with self.adapters(voicetel=fake):
            root = self.Request._create_plan([
                dict(company_id=self.company.id, carrier='voicetel', action='order', e164=E164,
                     payload={'numbers': [E164], 'route': 'voiceml'}, price_estimate=2.0),
                dict(company_id=self.company.id, carrier='voicetel', action='assign', line_kind='direct',
                     assignee_user_id=self.user.id)])
            step = root.step_ids
            self.confirm(root)
            self.assertEqual((root.state, step.state), ('queued', 'queued'))
            self.assertFalse(step._is_ready())
            self.run_submit()
        self.assertEqual((root.state, step.state), ('done', 'done'))
        self.assertEqual(fake.calls_of('land'), [(self.company.id, E164, None)])
        self.assertEqual(fake.calls_of('assign')[0][1:], (E164, 'direct', self.user.id, False, False, False))
