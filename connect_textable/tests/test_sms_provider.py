"""Textable as a company's Odoo SMS provider: routing, the default sender,
the mapping of every outcome onto an sms.sms state, and the idempotency of
a resend. Every request goes to FakeTextable; none leaves the process."""
import json
from uuid import uuid4

import requests

from odoo.addons.sms.tools.sms_api import SmsApi
from odoo.tests import new_test_user, tagged

from odoo.addons.connect_textable.tools.sms_api import SmsApiTextable

from .common import (
    CONTACT, NOT_NANP, SENDER_A, SENDER_B, FakeTextable, TextableSendCase, sha256_hex)


@tagged('post_install', '-at_install')
class TestSmsProvider(TextableSendCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.company.sudo().sms_provider = 'textable'

    def _sms(self, number=CONTACT, body='Hello from Odoo'):
        return self.env['sms.sms'].create({'number': number, 'body': body})

    def _send_sms(self, sms, fake):
        """sms.send() against the fake Textable host, as the superuser."""
        with self.enter_registry_test_mode(), fake.installed():
            sms.send(unlink_failed=False, unlink_sent=False)
        sms.invalidate_recordset()
        return sms

    def _batch(self, fake, number=CONTACT, body='Hello from Odoo'):
        """The one result the Textable API gives for one message."""
        api = self.company._get_sms_api_class()(self.env)
        api._set_company(self.company)
        message = {'content': body, 'numbers': [{'uuid': uuid4().hex, 'number': number}]}
        with self.enter_registry_test_mode(), fake.installed():
            return api._send_sms_batch([message])[0]

    def _assert_error(self, sms, failure_type):
        self.assertEqual(sms.state, 'error')
        self.assertEqual(sms.failure_type, failure_type)

    # ------------------------------------------------------------------
    # Routing
    # ------------------------------------------------------------------

    def test_the_provider_choice_routes_a_company_to_textable(self):
        self.assertIn('textable', dict(self.env['res.company']._fields['sms_provider'].selection))
        self.assertTrue(issubclass(self.company._get_sms_api_class(), SmsApiTextable))
        sms = self._sms()
        routed = list(sms._split_by_api())
        self.assertEqual(len(routed), 1)
        api, records = routed[0]
        self.assertIsInstance(api, SmsApiTextable)
        self.assertEqual(api.company, self.company)
        self.assertEqual(records, sms)

    def test_other_providers_keep_their_own_sender(self):
        self.company.sudo().sms_provider = 'iap'
        self.assertTrue(issubclass(self.company._get_sms_api_class(), SmsApi))
        api, records = next(iter(self._sms()._split_by_api()))
        self.assertNotIsInstance(api, SmsApiTextable)

    def test_the_send_batch_is_small_for_textable_only(self):
        sms = self._sms()
        self.assertEqual(sms._get_send_batch_size(), 10)
        self.env['ir.config_parameter'].sudo().set_param(
            'connect_textable.sms.session.batch.size', '3')
        self.assertEqual(sms._get_send_batch_size(), 3)
        self.company.sudo().sms_provider = 'iap'
        self.assertEqual(
            sms._get_send_batch_size(),
            int(self.env['ir.config_parameter'].sudo().get_param('sms.session.batch.size', 500)))

    def test_the_failure_type_of_a_blacklisted_notification_is_known(self):
        self.assertIn(
            'sms_blacklist', dict(self.env['mail.notification']._fields['failure_type'].selection))

    def test_the_category_comes_from_the_context(self):
        Sms = self.env['sms.sms']
        self.assertFalse(self._sms().connect_category)
        categorized = Sms.with_context(connect_sms_category='transactional').create(
            {'number': CONTACT, 'body': 'Update'})
        self.assertEqual(categorized.connect_category, 'transactional')
        explicit = Sms.with_context(connect_sms_category='transactional').create(
            {'number': CONTACT, 'body': 'Offer', 'connect_category': 'marketing'})
        self.assertEqual(explicit.connect_category, 'marketing')

    # ------------------------------------------------------------------
    # The default sender
    # ------------------------------------------------------------------

    def test_an_accepted_send_goes_from_the_first_assigned_number(self):
        fake = FakeTextable(200)
        sms = self._send_sms(self._sms(body='Meeting moved to 3pm'), fake)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(json.loads(fake.calls[0].request.body), {
            'to': CONTACT, 'from': SENDER_A, 'message': 'Meeting moved to 3pm'})
        message = self._messages(to_number=CONTACT)
        self.assertEqual(len(message), 1)
        self.assertEqual(message.textable_number_id, self.number_a)
        self.assertEqual(
            message.sender_user, self.sender_user,
            'A send made by the superuser is attributed to the line\'s own user')
        self.assertEqual(sms.state, 'pending')

    def test_the_requesting_user_is_recorded_beside_the_line_user(self):
        requester = new_test_user(
            self.env, login='sms-requester-%s' % self.run_tag, groups='base.group_user')
        sms = self.env['sms.sms'].with_user(requester).sudo().create(
            {'number': CONTACT, 'body': 'Asked for by someone else'})
        self._send_sms(sms, FakeTextable(200))
        message = self._messages(to_number=CONTACT)
        self.assertEqual(message.sender_user, self.sender_user)
        self.assertEqual(message.textable_requested_by_id, requester)
        self.assertEqual(self._intents().requested_by_id, requester)

    def test_an_archived_or_unassigned_number_is_not_the_default(self):
        self.number_a.active = False
        fake = FakeTextable(200, 200)
        self._send_sms(self._sms(body='From the second number'), fake)
        self.assertEqual(json.loads(fake.calls[0].request.body)['from'], SENDER_B)
        self.number_a.active = True
        self.number_a.user_ids = [(5, 0, 0)]
        self._send_sms(self._sms(body='Again from the second number'), fake)
        self.assertEqual(json.loads(fake.calls[1].request.body)['from'], SENDER_B)

    def test_no_assigned_number_refuses_every_message(self):
        (self.number_a | self.number_b).write({'user_ids': [(5, 0, 0)]})
        fake = FakeTextable()
        sms = self._send_sms(self._sms(), fake)
        self._assert_error(sms, 'sms_server')
        result = self._batch(fake)
        self.assertEqual(result['state'], 'server_error')
        self.assertIn('No Textable sender', result['failure_reason'])
        self.assertEqual(fake.calls, [])
        self.assertFalse(self._intents())

    # ------------------------------------------------------------------
    # Outcomes
    # ------------------------------------------------------------------

    def test_an_accepted_send_is_sent_and_never_delivered(self):
        sms = self._send_sms(self._sms(), FakeTextable(200))
        self.assertEqual(sms.state, 'pending', 'Textable reports no delivery')
        self.assertFalse(sms.failure_type)
        message = self._messages(to_number=CONTACT)
        self.assertEqual(message.textable_state, 'sent_unconfirmed')

    def test_an_opt_out_maps_to_the_blacklist_failure(self):
        self.env['phone.blacklist'].sudo()._add([CONTACT])
        fake = FakeTextable()
        sms = self._send_sms(self._sms(), fake)
        self._assert_error(sms, 'sms_blacklist')
        result = self._batch(fake)
        self.assertEqual(result['state'], 'sms_blacklist')
        self.assertIn('recipient_opted_out', result['failure_reason'])
        self.assertEqual(fake.calls, [])
        self.env.invalidate_all()
        self.assertEqual(
            self._intents().mapped('refusal_code'), ['recipient_opted_out'] * 2,
            'Each refusal is recorded as a refused intent, and nothing else')

    def test_a_bad_number_maps_to_the_number_format_failure(self):
        fake = FakeTextable()
        sms = self._send_sms(self._sms(number=NOT_NANP), fake)
        self._assert_error(sms, 'sms_number_format')
        result = self._batch(fake, number=NOT_NANP)
        self.assertEqual(result['state'], 'wrong_number_format')
        self.assertIn('destination_not_nanp', result['failure_reason'])
        self.assertEqual(fake.calls, [])

    def test_a_missing_number_maps_to_the_missing_number_failure(self):
        fake = FakeTextable()
        sms = self._send_sms(self._sms(number=False), fake)
        self._assert_error(sms, 'sms_number_missing')
        self.assertEqual(self._batch(fake, number=False)['state'], 'sms_number_missing')
        self.assertEqual(fake.calls, [])

    def test_any_other_gate_refusal_is_a_server_error(self):
        self.number_a.campaign_state = 'not_approved'
        fake = FakeTextable()
        sms = self._send_sms(self._sms(), fake)
        self._assert_error(sms, 'sms_server')
        result = self._batch(fake)
        self.assertEqual(result['state'], 'server_error')
        self.assertIn('campaign_not_approved', result['failure_reason'])
        self.assertEqual(fake.calls, [])

    def test_a_definite_failure_is_a_server_error_with_its_reason(self):
        sms = self._send_sms(self._sms(), FakeTextable(400))
        self._assert_error(sms, 'sms_server')
        self.assertEqual(self._messages(to_number=CONTACT).textable_state, 'failed')
        result = self._batch(FakeTextable(400))
        self.assertEqual(result['state'], 'server_error')
        self.assertIn('Textable refused the request', result['failure_reason'])

    # ------------------------------------------------------------------
    # One message, one post
    # ------------------------------------------------------------------

    def test_the_intent_key_is_bound_to_the_sms_uuid(self):
        sms = self._sms()
        self._send_sms(sms, FakeTextable(200))
        expected = sha256_hex('caller|%s|%s|sms.sms:%s' % (
            self.number_a.id, self.sender_user.id, sms.uuid))
        self.assertEqual(self._intents().send_key, expected)

    def test_sending_the_same_sms_again_posts_nothing(self):
        sms = self._send_sms(self._sms(), FakeTextable(200))
        sms.sudo().write({'state': 'outgoing'})
        again = FakeTextable()
        self._send_sms(sms, again)
        self.assertEqual(again.calls, [], 'An accepted send was posted again')
        self.assertEqual(sms.state, 'pending')
        self.assertEqual(len(self._messages(to_number=CONTACT)), 1)
        self.assertEqual(len(self._intents()), 1)

    def test_an_unknown_outcome_is_an_error_and_is_not_resent(self):
        fake = FakeTextable(requests.exceptions.ReadTimeout('read timed out'))
        sms = self._send_sms(self._sms(), fake)
        self.assertEqual(len(fake.calls), 1)
        self._assert_error(sms, 'sms_server')
        self.assertEqual(self._messages(to_number=CONTACT).textable_state, 'unknown')
        sms.sudo().write({'state': 'outgoing'})
        again = FakeTextable()
        self._send_sms(sms, again)
        self.assertEqual(again.calls, [], 'An unknown outcome was posted again')
        self.assertEqual(sms.state, 'error')
