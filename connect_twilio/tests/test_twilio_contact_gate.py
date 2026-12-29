# -*- coding: utf-8 -*-
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged

from odoo.addons.connect.tools.contact_contract import ContactRefused, get_code
from odoo.tools import mute_logger

from twilio.http.http_client import TwilioHttpClient

from ..tools.contact_http_client import ContactHttpClient
from .common_contact import SID, TwilioContactCommon

PERSON = '+12025550601'
OTHER_PERSON = '+12025550602'
LINE_A = '+12025550691'
LINE_B = '+12025550692'


@tagged('post_install', '-at_install')
class TestTwilioContactGate(TwilioContactCommon):

    def setUp(self):
        super().setUp()
        self.line(LINE_A)
        self.line(LINE_B)
        self.Message = self.env['connect.message'].sudo()

    def text(self, to, line, whatsapp=False):
        return self.Message._twilio_send(to, line, 'Hello', None, None, whatsapp=whatsapp)

    def last(self):
        return self.decisions(origin_key='twilio')[-1]

    def last_hits(self):
        return self.hits({'decision_id': self.last().id})

    def send(self, to, whatsapp=False):
        settings = type(self.env['connect.settings'])
        with patch.object(settings, '_get_message_provider', return_value='twilio'):
            return self.Message.send(to, 'Hello', outgoing_callerid=LINE_A, whatsapp=whatsapp)

    def test_a_text_through_the_wrapper_is_decided_once_at_the_carrier(self):
        with self.carrier() as sent:
            message = self.send(PERSON)
        self.assertEqual(len(sent), 1)
        row = self.last()
        self.assertEqual((row.path, row.verdict), ('wrapper', 'allow'))
        self.assertEqual((message.to_number, message.message_sid), (PERSON, 'SM%032d' % 1))

    def test_blacklisted_number_is_not_texted_on_twilio(self):
        self.blacklist(PERSON)
        with self.carrier() as sent, self.assertRaisesRegex(ValidationError, 'phone blacklist'):
            self.send(PERSON)
        self.assertFalse(sent)

    def test_blacklisted_number_still_called_and_observed(self):
        self.blacklist(PERSON)
        with self.carrier() as sent, self.gate._wrapper_admission('twilio', 'call', PERSON):
            self.client().calls.create(to=PERSON, from_=LINE_A, url='https://example.com/twiml')
        self.assertEqual(len(sent), 1)
        row = self.last()
        self.assertEqual((row.path, row.channel, row.verdict, row.code), ('wrapper', 'call', 'allow', 'revocation_reach'))
        self.assertNotIn(('token_mismatch', 'coverage'), self.last_hits())

    def test_admitted_call_to_another_destination_is_a_token_mismatch(self):
        with self.carrier(), self.gate._wrapper_admission('twilio', 'call', PERSON):
            self.client().calls.create(to=OTHER_PERSON, from_=LINE_A, url='https://example.com/twiml')
        self.assertIn(('token_mismatch', 'coverage'), self.last_hits())
        self.assertEqual(self.last().verdict, 'allow')

    def test_twilio_same_line_stop_enforced_other_line_observed(self):
        self.carrier_optout('on')
        self.revoke(PERSON, LINE_A, 'STOP')
        with self.carrier() as sent:
            with self.assertRaises(ContactRefused) as caught:
                self.text(PERSON, LINE_A)
            self.assertFalse(sent)
            self.text(PERSON, LINE_B)
        refused = caught.exception.decision
        self.assertEqual((refused['code'], refused['deny_class'], refused['enforced']),
                         ('recipient_opted_out', 'fcc_revocation', True))
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.last().verdict, 'allow')
        self.assertIn(('revocation_reach', 'revocation_reach'), self.last_hits())

    def test_twilio_sms_stop_does_not_refuse_whatsapp_and_whatsapp_stop_is_observed(self):
        self.carrier_optout('on')
        self.revoke(PERSON, LINE_A, 'STOP')
        self.revoke(OTHER_PERSON, LINE_A, 'STOP', channel='whatsapp')
        with self.carrier() as sent:
            self.text(PERSON, LINE_A, whatsapp=True)
            self.assertEqual(self.last().channel, 'whatsapp')
            self.assertNotIn(('recipient_opted_out', 'fcc_revocation'), self.last_hits())
            self.text(OTHER_PERSON, LINE_A)
            self.assertEqual(self.last().verdict, 'allow')
            self.assertIn(('revocation_reach', 'revocation_reach'), self.last_hits())
        self.assertEqual(len(sent), 2)

    def test_twilio_honoured_row_restores_on_provider_opt_in_words(self):
        self.carrier_optout('on')
        with self.carrier() as sent:
            for restore in ('YES', 'UNSTOP', 'START'):
                self.revoke(PERSON, LINE_A, 'STOP')
                with self.assertRaises(ContactRefused):
                    self.text(PERSON, LINE_A)
                self.revoke(PERSON, LINE_A, restore)
                self.text(PERSON, LINE_A)
                self.assertNotIn(('recipient_opted_out', 'fcc_revocation'), self.last_hits(), restore)
        self.assertEqual(len(sent), 3)

    def test_honour_row_needs_carrier_optout_handling_on(self):
        self.revoke(PERSON, LINE_A, 'STOP')
        with self.carrier() as sent:
            for state in (False, 'unknown', 'off'):
                self.carrier_optout(state)
                self.text(PERSON, LINE_A)
                self.assertEqual(self.last().verdict, 'allow', state)
            self.carrier_optout('on')
            with self.assertRaises(ContactRefused):
                self.text(PERSON, LINE_A)
        self.assertEqual(len(sent), 3)

    def test_sms_twilio_sender_without_connect_line_is_observed(self):
        self.carrier_optout('on')
        elsewhere = '+12025550699'
        self.revoke(PERSON, elsewhere, 'STOP')
        request = self.gate._request('sms_twilio', 'sms', PERSON, 'wrapper', sender=elsewhere)
        decision = self.gate._decide(request, raising=True)
        self.assertEqual(decision['verdict'], 'allow')
        self.assertIn(('revocation_reach', 'revocation_reach'), self.hits(decision))
        self.line(elsewhere)
        with self.assertRaises(ContactRefused):
            self.gate._decide(request, raising=True)

    @mute_logger('odoo.sql_db')
    def test_admission_fault_still_reaches_the_carrier(self):
        partner = self.env['res.partner'].create({'name': 'Before the carrier'})

        def broken(*args, **kwargs):
            self.env.cr.execute('SELECT * FROM connect_contact_no_such_table')

        with self.carrier() as sent, patch.object(ContactHttpClient, '_contact', side_effect=broken), \
                self.assertLogs('odoo.addons.connect_twilio.tools.contact_http_client', level='ERROR'):
            self.assertTrue(self.text(PERSON, LINE_A).message_sid)
            self.assertTrue(self.text(PERSON, LINE_A, whatsapp=True).message_sid)
        self.assertEqual(len(sent), 2)
        self.assertTrue(sent[1][2]['To'].startswith('whatsapp:'))
        row = self.last()
        self.assertEqual((row.verdict, row.would_verdict, row.code, row.enforced),
                         ('allow', 'deny', 'gate_error', False))
        execution = self.env['connect.contact.execution'].sudo().search([('decision_id', '=', row.id)])
        self.assertEqual(execution.resource, 'messages')
        partner.write({'name': 'After the carrier'})
        self.env.flush_all()
        self.env.cr.execute('SELECT name FROM res_partner WHERE id = %s', [partner.id])
        self.assertEqual(self.env.cr.fetchone()[0], 'After the carrier')

    @mute_logger('odoo.sql_db')
    def test_admission_fault_still_refuses_an_honoured_revocation(self):
        self.carrier_optout('on')
        self.revoke(PERSON, LINE_A, 'STOP')

        def broken(*args, **kwargs):
            self.env.cr.execute('SELECT * FROM connect_contact_no_such_table')

        with self.carrier() as sent, patch.object(ContactHttpClient, '_contact', side_effect=broken), \
                self.assertLogs('odoo.addons.connect_twilio.tools.contact_http_client', level='ERROR'):
            refused = self.refusal(self.text, PERSON, LINE_A)
            self.assertTrue(self.text(OTHER_PERSON, LINE_A).message_sid)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][2]['To'], OTHER_PERSON)
        self.assertEqual((refused['code'], refused['deny_class'], refused['enforced']),
                         ('recipient_opted_out', 'fcc_revocation', True))
        self.assertIn(('gate_error', False), self.hits(refused))
        self.assertEqual(self.last().verdict, 'allow')

    def test_stop_inbound_writes_intake(self):
        params = {
            'AccountSid': SID, 'SmsStatus': 'received', 'MessageSid': 'SMinbound1',
            'From': PERSON, 'To': LINE_A, 'Body': 'STOP', 'NumMedia': '0',
        }
        self.Message.receive(params)
        self.Message.receive(dict(params, MessageSid='SMinbound2', From='whatsapp:' + OTHER_PERSON,
                                  To='whatsapp:' + LINE_A))
        Revocation = self.env['connect.contact.revocation'].sudo()
        sms = Revocation.search([('external_id', '=', 'SMinbound1')])
        self.assertEqual((sms.source, sms.channel, sms.kind, sms.keyword, sms.line_e164),
                         ('twilio', 'sms', 'keyword', 'stop', LINE_A))
        self.assertEqual(sms.subject_commitment, self.subject(PERSON))
        self.assertEqual(Revocation.search([('external_id', '=', 'SMinbound2')]).channel, 'whatsapp')

    def failed(self, message_type='sms'):
        return self.Message.create({
            'from_number': LINE_A, 'to_number': PERSON, 'body': 'Hello', 'status': 'failed',
            'message_type': message_type})

    def retry(self, message):
        settings = type(self.env['connect.settings'])
        with patch.object(settings, '_get_message_provider', return_value='twilio'):
            message.action_retry()

    def whatsapp_window(self):
        """An online sender, and a message from the person within the last 24 hours."""
        self.env.user.group_ids += self.env.ref('connect.group_user')
        self.env['connect.whatsapp_sender'].sudo().create({
            'number': LINE_A, 'sid': 'XE' + '1' * 32, 'status': 'ONLINE'})
        self.Message.receive({
            'AccountSid': SID, 'SmsStatus': 'received', 'MessageSid': 'SM' + '9' * 32, 'NumMedia': '0',
            'From': 'whatsapp:' + PERSON, 'To': 'whatsapp:' + LINE_A, 'Body': 'Hello'})

    def assert_refused(self, code):
        """A text, a WhatsApp message and the retry of each say they were refused, and why."""
        reason = get_code(code).help
        with self.carrier() as sent:
            for whatsapp in (False, True):
                before = self.Message.search_count([])
                refused = self.refusal(self.send, PERSON, whatsapp=whatsapp)
                self.assertEqual((refused['code'], refused['user_message']), (code, reason))
                self.assertEqual(self.Message.search_count([]), before)
                message = self.failed('WhatsApp' if whatsapp else 'sms')
                self.retry(message)
                self.assertEqual((message.status, message.error_code, message.error_message, message.contact_refused),
                                 ('failed', code, reason, True))
        self.assertFalse(sent)

    def test_the_kill_switch_is_named_on_every_path(self):
        self.whatsapp_window()
        with self.kill_switch():
            self.assert_refused('kill_switch')

    def test_an_opt_out_is_named_on_every_path(self):
        self.whatsapp_window()
        self.carrier_optout('on')
        # An opt-out from WhatsApp is only recorded until an administrator enforces it.
        self.set_state('revocation_reach', 'enforce')
        self.revoke(PERSON, LINE_A, 'STOP', channel='whatsapp')
        self.assert_refused('revocation_reach')

    def test_a_text_opt_out_is_named_on_a_text_and_its_retry(self):
        self.carrier_optout('on')
        self.revoke(PERSON, LINE_A, 'STOP')
        reason = get_code('recipient_opted_out').help
        with self.carrier() as sent:
            self.assertEqual(self.refusal(self.send, PERSON)['user_message'], reason)
            message = self.failed()
            self.retry(message)
        self.assertFalse(sent)
        self.assertEqual((message.error_message, message.contact_refused), (reason, True))

    def test_only_an_unknown_outcome_reads_unconfirmed(self):
        with patch.object(TwilioHttpClient, 'request', side_effect=TimeoutError('no answer')):
            message = self.send(PERSON)
        self.assertEqual((message.status, message.contact_refused), ('unconfirmed', False))
        self.assertIn('Send unconfirmed', message.error_message)

    def test_a_refusal_is_not_a_validation_error(self):
        with self.kill_switch(), self.carrier() as sent, self.assertRaises(ContactRefused) as caught:
            self.text(PERSON, LINE_A)
        self.assertNotIsInstance(caught.exception, ValidationError)
        self.assertFalse(sent)

    def test_action_retry_records_refusal(self):
        message = self.failed()
        with self.kill_switch(), self.carrier() as sent:
            self.retry(message)
        self.assertFalse(sent)
        self.assertEqual((message.has_error, message.error_code), (True, 'kill_switch'))
        row = self.decisions(origin_key='twilio')[-1]
        self.assertEqual((row.code, row.verdict, row.enforced), ('kill_switch', 'deny', True))
