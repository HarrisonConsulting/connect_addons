"""The Textable send gate consulting the SMS policy: the 10DLC use case,
marketing consent, quiet hours, and a refused intent with its reason for
every refusal. Every request goes to FakeTextable; none leaves the process."""
from datetime import datetime, time, timedelta

from odoo import fields
from odoo.tests import tagged

from odoo.addons.connect.tools.contact_contract import ContactRefused
from odoo.addons.connect_textable.models.message import TextableGateError

from .common import CONTACT, CONTACT_2, CONTACT_3, FakeTextable, TextableSendCase


@tagged('post_install', '-at_install')
class TestGatePolicy(TextableSendCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Consent = cls.env['connect.contact.consent']
        cls.Policy = cls.env['connect.sms.policy']
        cls.contact = cls.env['res.partner'].create({
            'name': 'Gate policy contact %s' % cls.run_tag, 'phone': CONTACT, 'tz': 'UTC'})

    def _open_all_day(self):
        return self.Policy.create({
            'company_id': self.number_a.company_id.id, 'send_from': 0.0, 'send_until': 24.0})

    def _consent(self, number=None, phone=CONTACT, category='marketing'):
        return self.Consent.create({
            'channel_scope': 'sms', 'phone_e164': phone,
            'textable_number_id': (number or self.number_a).id,
            'kind': 'marketing' if category == 'marketing' else 'informational',
            'partner_id': self.contact.id, 'source': 'contract',
            'evidence_ref': 'Ticked the offers box on the booking page.',
            'wording': 'Yes, text me offers.'})

    def _send_as(self, recipient, body, fake, category=None, **context):
        """send() as the assigned Connect user, in the given category."""
        if category:
            context['connect_sms_category'] = category
        Message = self.env['connect.message'].with_user(self.sender_user).with_context(**context)
        with self.enter_registry_test_mode(), fake.installed():
            return Message.send(recipient, body).sudo()

    def _refused(self, code, recipient, body, category=None, **context):
        """Send, expect the gate to refuse with ``code``, and return the
        refused intent it recorded. No assertRaises: its savepoint would roll
        the recorded refusal back."""
        fake = FakeTextable()
        before = self._intents()
        try:
            self._send_as(recipient, body, fake, category=category, **context)
        except TextableGateError as error:
            self.assertEqual(error.textable_code, code)
        else:
            self.fail('The gate did not refuse %s' % code)
        self.assertEqual(fake.calls, [], 'A refused send must make no HTTP call')
        self.env.invalidate_all()
        refused = self._intents() - before
        self.assertEqual(len(refused), 1, 'Each refusal records one refused intent')
        self.assertRecordValues(refused, [{
            'state': 'refused', 'refusal_code': code, 'number_id': self.number_a.id,
            'to_number': recipient, 'outcome': False, 'from_number': False,
            'user_id': self.sender_user.id}])
        self.assertIn(code, refused.refusal_reason)
        self.assertFalse(self._messages(to_number=recipient, body=body))
        return refused

    # ------------------------------------------------------------------
    # The 10DLC use case
    # ------------------------------------------------------------------

    def test_an_uncategorized_send_is_transactional(self):
        self.number_a.campaign_use_case = 'unset'
        message = self._send_as(CONTACT_2, 'Your order shipped', FakeTextable(200))
        self.assertEqual(message.textable_state, 'sent_unconfirmed')

    def test_an_unset_use_case_refuses_marketing(self):
        self.number_a.campaign_use_case = 'unset'
        self._consent()
        refused = self._refused('category_outside_use_case', CONTACT, 'Spring offer', 'marketing')
        self.assertEqual(refused.category, 'marketing')

    def test_a_marketing_use_case_refuses_transactional(self):
        self.number_a.campaign_use_case = 'marketing'
        refused = self._refused(
            'category_outside_use_case', CONTACT, 'Your order shipped', 'transactional')
        self.assertEqual(refused.category, 'transactional')

    def test_an_unknown_category_is_refused(self):
        self._refused('invalid_category', CONTACT, 'Whatever this is', 'promotional')

    # ------------------------------------------------------------------
    # Consent
    # ------------------------------------------------------------------

    def test_marketing_needs_a_standing_consent_on_the_sending_number(self):
        self.number_a.campaign_use_case = 'mixed'
        self._open_all_day()
        self._refused('marketing_without_consent', CONTACT, 'Offer without consent', 'marketing')
        self._consent(number=self.number_b)
        self._refused('marketing_without_consent', CONTACT, 'Offer, consent elsewhere', 'marketing')
        consent = self._consent()
        message = self._send_as(CONTACT, 'Offer with consent', FakeTextable(200), 'marketing')
        self.assertEqual(message.textable_state, 'sent_unconfirmed')
        consent.action_revoke()
        self._refused('marketing_without_consent', CONTACT, 'Offer after revoke', 'marketing')

    def test_transactional_needs_no_consent(self):
        self.number_a.campaign_use_case = 'mixed'
        message = self._send_as(CONTACT_2, 'Appointment moved', FakeTextable(200), 'transactional')
        self.assertEqual(message.textable_state, 'sent_unconfirmed')

    def test_a_blacklisted_number_is_refused_with_its_reason(self):
        self.env['phone.blacklist'].sudo()._add([CONTACT_3])
        self._refused('recipient_opted_out', CONTACT_3, 'To an opted-out contact')

    def test_a_keyword_reply_context_does_not_unlock_an_opted_out_phone(self):
        self.env['phone.blacklist'].sudo()._add([CONTACT_3])
        unrelated = self._send_as(CONTACT_2, 'Some earlier text', FakeTextable(200))
        self._refused('recipient_opted_out', CONTACT_3, 'Anything at all',
                      connect_sms_keyword_reply=unrelated.id)
        self._refused('recipient_opted_out', CONTACT_3, 'Anything at all',
                      connect_sms_keyword_reply='%s' % unrelated.id)

    # ------------------------------------------------------------------
    # Quiet hours
    # ------------------------------------------------------------------

    def test_marketing_waits_out_quiet_hours(self):
        """The contact is in UTC; the window closes at the current UTC hour,
        so the send waits until it opens again."""
        self.number_a.campaign_use_case = 'mixed'
        self._consent()
        now = fields.Datetime.now()
        if now.hour >= 1:
            window, opens = (0.0, float(now.hour)), datetime.combine(
                now.date() + timedelta(days=1), time(0))
        else:
            window, opens = (1.0, 24.0), datetime.combine(now.date(), time(1))
        self.Policy.create({'company_id': self.number_a.company_id.id,
                            'send_from': window[0], 'send_until': window[1]})
        refused = self._refused('quiet_hours', CONTACT, 'Late offer', 'marketing')
        self.assertEqual(refused.deferred_until, opens)
        message = self._send_as(CONTACT, 'Late notice', FakeTextable(200), 'transactional')
        self.assertEqual(message.textable_state, 'sent_unconfirmed',
                         'Quiet hours held a transactional send')

    def test_quiet_hours_follow_the_contact_then_the_company(self):
        Policy = self.Policy
        chicago = self.env['res.partner'].create({'name': 'Chicago', 'tz': 'America/Chicago'})
        # 2026-01-15 13:30 UTC is 07:30 in Chicago (CST): quiet until 08:00 CST.
        now = datetime(2026, 1, 15, 13, 30)
        self.assertEqual(
            Policy._quiet_hours_resume(self.number_a, CONTACT, chicago, now),
            datetime(2026, 1, 15, 14, 0))
        # 14:30 UTC is 08:30 in Chicago: open.
        self.assertIsNone(Policy._quiet_hours_resume(
            self.number_a, CONTACT, chicago, datetime(2026, 1, 15, 14, 30)))
        # 03:00 UTC is 21:00 the day before in Chicago: quiet until 08:00 CST.
        self.assertEqual(
            Policy._quiet_hours_resume(self.number_a, CONTACT, chicago,
                                       datetime(2026, 1, 16, 3, 0)),
            datetime(2026, 1, 16, 14, 0))
        self.number_a.company_id.partner_id.tz = 'America/New_York'
        self.assertEqual(
            Policy._recipient_zones(self.number_a, '+13125550999', self.env['res.partner']),
            ('America/New_York',))
        self.assertEqual(Policy._recipient_zones(self.number_a, CONTACT, chicago),
                         ('America/Chicago',))

    def test_an_unknown_time_zone_waits_for_every_nanp_edge(self):
        Policy = self.Policy
        self.number_a.company_id.partner_id.tz = False
        nobody = self.env['res.partner']
        # 17:00 UTC: 13:00 in Puerto Rico, 07:00 in Honolulu: quiet until 08:00 HST.
        self.assertEqual(
            Policy._quiet_hours_resume(self.number_a, '+13125550999', nobody,
                                       datetime(2026, 1, 15, 17, 0)),
            datetime(2026, 1, 15, 18, 0))
        # 19:00 UTC: 15:00 in Puerto Rico, 09:00 in Honolulu: open at both.
        self.assertIsNone(Policy._quiet_hours_resume(
            self.number_a, '+13125550999', nobody, datetime(2026, 1, 15, 19, 0)))

    # ------------------------------------------------------------------
    # Refused intents
    # ------------------------------------------------------------------

    def test_refused_intents_count_against_no_cap(self):
        self.number_a.write({'campaign_use_case': 'mixed', 'hourly_cap': 1,
                             'recipient_daily_cap': 1})
        self._refused('marketing_without_consent', CONTACT, 'Offer one', 'marketing')
        self._refused('marketing_without_consent', CONTACT, 'Offer two', 'marketing')
        message = self._send_as(CONTACT, 'Your order shipped', FakeTextable(200))
        self.assertEqual(message.textable_state, 'sent_unconfirmed')
        self._refused('sender_hourly_cap', CONTACT_2, 'Second send this hour')

    def test_an_sms_carries_its_category_to_the_gate(self):
        """Odoo SMS through Textable: a marketing text on a transactional
        line is refused, recorded, and is an sms.sms server error."""
        company = self.number_a.company_id
        company.sudo().sms_provider = 'textable'
        sms = self.env['sms.sms'].create(
            {'number': CONTACT, 'body': 'Weekend sale', 'connect_category': 'marketing'})
        fake = FakeTextable()
        with self.enter_registry_test_mode(), fake.installed():
            sms.send(unlink_failed=False, unlink_sent=False)
        sms.invalidate_recordset()
        self.assertEqual(sms.state, 'error')
        self.assertEqual(sms.failure_type, 'sms_server')
        self.assertEqual(fake.calls, [])
        self.env.invalidate_all()
        refused = self._intents()
        self.assertRecordValues(refused, [{
            'state': 'refused', 'refusal_code': 'category_outside_use_case',
            'category': 'marketing', 'to_number': CONTACT}])

    def test_an_sms_held_by_quiet_hours_stays_outgoing(self):
        """A marketing text refused for quiet hours is not failed: the
        queue offers it to the gate again once the window opens."""
        self.number_a.campaign_use_case = 'mixed'
        self._consent()
        now = fields.Datetime.now()
        window = (0.0, float(now.hour)) if now.hour >= 1 else (1.0, 24.0)
        self.Policy.create({'company_id': self.number_a.company_id.id,
                            'send_from': window[0], 'send_until': window[1]})
        self.number_a.company_id.sudo().sms_provider = 'textable'
        sms = self.env['sms.sms'].create(
            {'number': CONTACT, 'body': 'Late sale', 'connect_category': 'marketing'})
        fake = FakeTextable()
        with self.enter_registry_test_mode(), fake.installed():
            sms.send(unlink_failed=False, unlink_sent=False)
        sms.invalidate_recordset()
        self.assertEqual(sms.state, 'outgoing')
        self.assertFalse(sms.failure_type)
        self.assertEqual(fake.calls, [])
        self.env.invalidate_all()
        self.assertEqual(self._intents().refusal_code, 'quiet_hours')

    def test_a_mass_composer_text_is_marketing_and_needs_consent(self):
        self.number_a.campaign_use_case = 'mixed'
        self.number_a.company_id.sudo().sms_provider = 'textable'
        composer = self.env['sms.composer'].with_user(self.sender_user).create({
            'composition_mode': 'mass', 'res_model': 'res.partner',
            'res_ids': repr([self.contact.id]), 'body': 'Spring sale',
            'mass_keep_log': False})
        # The mass path itself: another carrier's composer override answers
        # _action_send_sms for a single number and never reaches it.
        composer._action_send_sms_mass()
        sms = self.env['sms.sms'].sudo().search([('partner_id', '=', self.contact.id)])
        self.assertEqual(sms.connect_category, 'marketing')
        fake = FakeTextable()
        with self.enter_registry_test_mode(), fake.installed():
            sms.send(unlink_failed=False, unlink_sent=False)
        sms.invalidate_recordset()
        self.assertEqual(sms.state, 'error')
        self.assertEqual(fake.calls, [])
        self.env.invalidate_all()
        self.assertEqual(self._intents().refusal_code, 'marketing_without_consent')

    def _send_expecting_refusal(self, code, body, caller_rolls_back=False, **kwargs):
        """_textable_send as the assigned user, expect ``code``, and return
        the refused intents it recorded (no assertRaises, as in _refused).

        A refusal made before the claim is recorded when the caller's
        transaction rolls back. A test cannot roll its cursor back, so with
        ``caller_rolls_back`` the hooks that rollback would run are run."""
        Message = self.env['connect.message'].with_user(self.sender_user)
        before = self._intents()
        try:
            with self.enter_registry_test_mode(), FakeTextable(200).installed():
                Message._textable_send(CONTACT, body, **kwargs)
        except TextableGateError as error:
            self.assertEqual(error.textable_code, code)
        else:
            self.fail('The send was not refused with %s' % code)
        if caller_rolls_back:
            with self.enter_registry_test_mode():
                self.env.cr.postrollback.run()
        self.env.invalidate_all()
        return (self._intents() - before).filtered(lambda intent: intent.state == 'refused')

    def test_an_archived_sender_refusal_is_recorded(self):
        self.number_a.active = False
        refused = self._send_expecting_refusal(
            'sender_inactive', 'From the archived line', caller_rolls_back=True,
            sender_number=self.number_a)
        self.assertRecordValues(refused, [{
            'refusal_code': 'sender_inactive', 'number_id': self.number_a.id,
            'to_number': CONTACT, 'requested_by_id': self.sender_user.id}])

    def test_an_idempotency_conflict_is_recorded(self):
        with self.enter_registry_test_mode(), FakeTextable(200).installed():
            self.env['connect.message'].with_user(self.sender_user)._textable_send(
                CONTACT, 'Keyed first', idempotency_key='conflict-key')
        refused = self._send_expecting_refusal(
            'idempotency_conflict', 'Keyed second', idempotency_key='conflict-key')
        self.assertRecordValues(refused, [{
            'refusal_code': 'idempotency_conflict', 'number_id': self.number_a.id}])

    # ------------------------------------------------------------------
    # The contact gate
    # ------------------------------------------------------------------

    def test_the_contact_gate_kill_switch_stops_a_textable_send(self):
        self.env['ir.config_parameter'].sudo().set_param('connect.contact_kill_switch', '1')
        with FakeTextable().installed() as fake, self.assertRaises(ContactRefused):
            self._send_as(CONTACT, 'Held by the kill switch', fake)
        self.assertFalse(fake.calls)
