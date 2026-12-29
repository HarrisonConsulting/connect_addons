"""STOP to a Connect number, against the texts Odoo's own SMS queue hands Twilio."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from odoo.addons.connect_twilio.models.message import CARRIER_OPTOUT_PARAM
from odoo.addons.connect_twilio.models.messaging_consent import OUT
from odoo.addons.connect_twilio.tests.test_stop_gate import CUSTOMER, LINE, StopGateCase, key
from odoo.tests import tagged


@tagged('post_install', '-at_install')
class TestQueuedStopGate(StopGateCase):

    def setUp(self):
        super().setUp()
        company = self.company.sudo()
        company.write({'sms_provider': 'twilio', 'sms_twilio_account_sid': self.account,
                       'sms_twilio_auth_token': 'x' * 32})
        company.sms_twilio_number_ids.unlink()
        self.env['sms.twilio.number'].sudo().create({
            'company_id': company.id, 'number': LINE, 'country_id': self.env.ref('base.us').id})

        def post(session, url, data=None, **kwargs):
            self.sent.append(dict(data))
            return MagicMock(ok=True, json=lambda: {'sid': key('SM')})
        self.startPatcher(patch('requests.Session.post', post))

    def _queue(self, **values):
        return self.env['sms.sms'].sudo().create({
            'number': CUSTOMER, 'body': 'Your visit is tomorrow', 'partner_id': self.partner.id,
            'record_company_id': self.company.id, **values})

    def test_the_queue_sends_before_a_stop(self):
        self._queue().send(unlink_sent=False)
        self.assertEqual([(row['To'], row['From']) for row in self.sent], [(CUSTOMER, LINE)])

    def test_a_queued_text_is_not_sent(self):
        text = self._queue()
        self._text('STOP')
        text.send(unlink_sent=False)
        self.assertFalse(self.sent)
        self.assertEqual((text.state, text.failure_type), ('error', 'sms_optout'))

    def test_a_stop_another_worker_records_during_the_send_counts(self):
        text = self._queue()
        consent = type(self.env['connect.twilio.messaging.consent'])
        seen = [False, OUT]
        with patch.object(consent, '_reason', side_effect=lambda *args, **kwargs: seen.pop(0) if seen else OUT):
            text.send(unlink_sent=False)
        self.assertFalse(self.sent)
        self.assertEqual(text.failure_type, 'sms_optout')

    def test_a_stop_during_a_batch_holds_the_texts_behind_it(self):
        second = '+12025550162'
        texts = self._queue(number=second) + self._queue()

        def post(session, url, data=None, **kwargs):
            self.sent.append(dict(data))
            self._text('STOP')
            return MagicMock(ok=True, json=lambda: {'sid': key('SM')})
        with patch('requests.Session.post', post):
            texts.send(unlink_sent=False)
        self.assertEqual([row['To'] for row in self.sent], [second])
        self.assertEqual((texts[1].state, texts[1].failure_type), ('error', 'sms_optout'))

    def test_a_start_sent_before_the_stop_does_not_open_the_queue(self):
        self._text('STOP')
        with self._sent_at(timedelta(seconds=-20)):
            self._text('START', OptOutType='START')
        self._queue().send(unlink_sent=False)
        self.assertFalse(self.sent)

    def test_the_record_says_the_person_opted_out(self):
        self._text('STOP')
        self._remind()
        notification = self.env['mail.notification'].sudo().search(
            [('sms_number', '=', CUSTOMER), ('notification_type', '=', 'sms')], order='id desc', limit=1)
        self.assertEqual((notification.notification_status, notification.failure_type), ('exception', 'sms_optout'))

    def test_start_opens_the_queue_again(self):
        self._text('STOP')
        self._start()
        self._queue().send(unlink_sent=False)
        self.assertEqual(len(self.sent), 1)

    def test_the_setting_for_the_carriers_own_handling_changes_nothing_here(self):
        for state in ('off', 'unknown', 'on'):
            self.env['ir.config_parameter'].sudo().set_param(CARRIER_OPTOUT_PARAM, state)
            text = self._queue()
            self._text('STOP')
            text.send(unlink_sent=False)
            self.assertEqual(text.failure_type, 'sms_optout', state)
        self.assertFalse(self.sent)

    def test_every_opt_out_connect_records_stops_the_queue(self):
        for word, params in (('REVOKE', {}), ('OPTOUT', {}), ('No more', {'OptOutType': 'STOP'})):
            self._start()
            text = self._queue()
            self._text(word, **params)
            text.send(unlink_sent=False)
            self.assertEqual(text.failure_type, 'sms_optout', word)
        self.assertFalse(self.sent)

    def test_consent_an_administrator_records_opens_the_queue_again(self):
        self._text('STOP')
        consent = self.env['connect.twilio.messaging.consent'].search([('recipient', '=', CUSTOMER)])
        consent.write({'next_source': 'offline', 'next_reference': 'Signed form'})
        consent.action_opt_in()
        consent._save({'provider_hold': False, 'sync_state': False})
        self._queue().send(unlink_sent=False)
        self.assertEqual(len(self.sent), 1)

    def _remind(self):
        self.partner.with_company(self.company)._message_sms('Your visit is tomorrow', sms_numbers=[CUSTOMER])
        self.env['sms.sms'].sudo().search([('number', '=', CUSTOMER), ('state', '=', 'outgoing')]).send(
            unlink_sent=False)

    def test_an_automatic_text_on_a_record_is_not_sent(self):
        self._text('STOP')
        self._remind()
        self.assertFalse(self.sent)

    def test_a_retried_text_is_not_sent(self):
        text = self._queue(state='error')
        self._text('STOP')
        text.resend_failed()
        self.assertFalse(self.sent)
