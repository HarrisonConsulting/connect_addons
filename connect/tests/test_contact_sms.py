# -*- coding: utf-8 -*-
from unittest.mock import patch

from odoo.tests import tagged

from ..models.contact_category_map import METHOD_CATEGORIES
from ..models.contact_gate import gated_sms_api_class
from ..tools.contact_contract import category_scope
from .common_contact import ContactCommon
from .test_contact_invariant import FakeIapApi

NUMBER = '+12025550201'


@tagged('post_install', '-at_install')
class TestContactSms(ContactCommon):

    def setUp(self):
        super().setUp()
        FakeIapApi.sent = []

    def _sms(self, count=1, number=NUMBER, **vals):
        return self.env['sms.sms'].sudo().create([
            {'number': number, 'body': 'Hello', **vals} for _ in range(count)])

    def test_comment_mode_sms_on_iap_is_observed(self):
        sms = self._sms()
        sms._send_with_api(FakeIapApi(self.env), unlink_sent=False)
        row = self.decisions(origin_key='iap')[-1]
        self.assertEqual((row.path, row.channel, row.verdict), ('wrapper', 'sms', 'allow'))
        self.assertEqual(FakeIapApi.sent, [sms.uuid])

    def test_direct_batch_takes_fallback_admission(self):
        api = gated_sms_api_class(FakeIapApi)(self.env)
        results = api._send_sms_batch([{'content': 'Hi', 'numbers': [{'number': NUMBER, 'uuid': 'u-direct'}]}])
        self.assertEqual(results, [{'uuid': 'u-direct', 'state': 'success'}])
        row = self.decisions(path='fallback')[-1]
        self.assertEqual(row.verdict, 'allow')
        execution = self.env['connect.contact.execution'].sudo().search([('decision_id', '=', row.id)])
        self.assertEqual(execution.path, 'fallback')

    def test_wrap_sees_sms_twilio_api_in_either_load_order(self):
        twilio_api = type('SmsApiTwilio', (FakeIapApi,), {})
        company = type(self.env.company)
        wrapped = company._get_sms_api_class
        self.assertTrue(wrapped._connect_contact_gate)
        self.assertTrue(self.env.company._get_sms_api_class()._connect_contact_gate)

        def later_override(self):
            return twilio_api

        with patch.object(company, '_get_sms_api_class', later_override):
            self.gate._wrap_sms_api_class()
            self.assertTrue(company._get_sms_api_class._connect_contact_gate)
            api = self.env.company._get_sms_api_class()(self.env)
            self.gate._wrap_sms_api_class()
            self.assertIs(self.env.company._get_sms_api_class(), type(api), 'wrapping twice is wrapping once')
        self.assertIs(company._get_sms_api_class, wrapped)
        self.assertIsInstance(api, twilio_api)
        sms = self._sms()
        sms._send_with_api(api, unlink_sent=False)
        rows = self.decisions(origin_key='sms_twilio')
        self.assertEqual(len(rows), 1, 'the queue send decides once, not again in the batch')
        self.assertEqual(rows.path, 'wrapper')
        self.assertEqual(FakeIapApi.sent, [sms.uuid])

    def test_batch_500_opens_no_extra_cursor(self):
        sms = self._sms(500)
        # IAP looks its account up on a cursor of its own, outside the gate.
        api = FakeIapApi(self.env)
        real_cursor = self.env.registry.cursor
        opened = []

        def cursor(*args, **kwargs):
            opened.append(1)
            return real_cursor(*args, **kwargs)

        with patch.object(self.env.registry, 'cursor', cursor):
            sms._send_with_api(api, unlink_sent=False)
        self.assertEqual(opened, [])
        self.assertEqual(len(FakeIapApi.sent), 500)
        self.assertEqual(set(sms.mapped('state')), {'pending'})
        self.assertEqual(len(self.decisions(origin_key='iap')), 500)

    def test_calendar_sms_mapped_transactional(self):
        Map = self.env['connect.contact.category_map']
        self.assertEqual(Map._resolve('calendar.event'), ('transactional', 'mapped'))
        self.assertEqual(Map._resolve('res.partner'), ('marketing', 'default'))
        request = self.request(res_model='calendar.event')
        self.assertEqual((request.category, request.category_source), ('transactional', 'mapped'))

    def _method_hook(self, model):
        if model not in self.env:
            self.skipTest('%s is not installed here; the census shows the gap' % model)
        row = next(r for r in METHOD_CATEGORIES if r[0] == model)
        wrapped = getattr(type(self.env[model]), row[1])
        self.assertEqual(wrapped._connect_contact_category, (row[2], row[3]))
        return row

    def test_sign_otp_mapped_transactional(self):
        row = self._method_hook('sign.request.item')
        self.assertEqual(row[2:], ('transactional', 'otp'))

    def test_followup_mapped_collections(self):
        row = self._method_hook('account.followup.report')
        self.assertEqual(row[2], 'collections')

    def test_method_hook_category_wins(self):
        with category_scope('collections', 'followup'):
            request = self.request(res_model='calendar.event')
        self.assertEqual((request.category, request.category_source), ('collections', 'mapped'))

    def test_refusal_sets_failure_type_on_notification(self):
        partner = self.env['res.partner'].create({'name': 'Notified', 'phone': NUMBER})
        message = partner.message_post(body='Hello', message_type='sms')
        notification = self.env['mail.notification'].sudo().create({
            'mail_message_id': message.id, 'res_partner_id': partner.id,
            'notification_type': 'sms', 'notification_status': 'ready',
        })
        sms = self._sms(mail_message_id=message.id, partner_id=partner.id)
        self.env['sms.tracker'].sudo().create({'sms_uuid': sms.uuid, 'mail_notification_id': notification.id})
        with self.kill_switch():
            sms._send_with_api(FakeIapApi(self.env), unlink_sent=False)
        self.assertEqual(sms.failure_type, 'sms_contact_refused')
        self.assertEqual(notification.failure_type, 'sms_contact_refused')
        self.assertEqual(notification.notification_status, 'exception')

    def test_failure_type_falls_back_without_bridge(self):
        Gate = type(self.gate)
        sms = self._sms()
        with patch.object(Gate, '_trace_lacks_refused', return_value=True):
            self.assertEqual(self.gate._sms_failure_type(sms), 'sms_contact_refused')
            if 'mailing_trace_id' in self.env['sms.tracker']._fields:
                mailing = self.env['mailing.mailing'].create({
                    'name': 'Fallback', 'subject': 'Fallback', 'mailing_type': 'sms', 'body_plaintext': 'Hi'})
                trace = self.env['mailing.trace'].create({
                    'trace_type': 'sms', 'mass_mailing_id': mailing.id,
                    'model': 'res.partner', 'res_id': self.env.user.partner_id.id,
                })
                self.env['sms.tracker'].sudo().create({'sms_uuid': sms.uuid, 'mailing_trace_id': trace.id})
                sms.invalidate_recordset()
                self.assertEqual(self.gate._sms_failure_type(sms), 'sms_optout')
            api = gated_sms_api_class(FakeIapApi)(self.env)
            with self.kill_switch():
                results = api._send_sms_batch([{'content': 'Hi', 'numbers': [{'number': NUMBER, 'uuid': 'u-fb'}]}])
        self.assertEqual(results, [{'uuid': 'u-fb', 'state': 'sms_optout'}])
        self.assertEqual(api.PROVIDER_TO_SMS_FAILURE_TYPE['sms_optout'], 'sms_optout')
