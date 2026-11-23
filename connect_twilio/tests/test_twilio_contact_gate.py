# -*- coding: utf-8 -*-
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged

from odoo.addons.connect.tools.contact_contract import ContactRefused
from odoo.tools import mute_logger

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
        return self.Message.client_send(to, line, 'Hello', whatsapp=whatsapp)

    def last(self):
        return self.decisions(origin_key='twilio')[-1]

    def last_hits(self):
        return self.hits({'decision_id': self.last().id})

    def test_blacklisted_number_still_texted_on_twilio_and_observed(self):
        self.blacklist(PERSON)
        settings = type(self.env['connect.settings'])
        with self.license_ok(), self.carrier() as sent, \
                patch.object(settings, '_get_message_provider', return_value='twilio'):
            self.Message.send(PERSON, 'Hello', outgoing_callerid=LINE_A)
        self.assertEqual(len(sent), 1)
        row = self.last()
        self.assertEqual((row.path, row.verdict, row.would_verdict, row.code),
                         ('wrapper', 'allow', 'deny', 'revocation_reach'))
        self.assertEqual(self.env['connect.message'].search([('to_number', '=', PERSON)]).message_sid, 'SM%032d' % 1)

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
            self.assertTrue(self.text(PERSON, LINE_A).sid)
            self.assertTrue(self.text(PERSON, LINE_A, whatsapp=True))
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
            self.assertTrue(self.text(OTHER_PERSON, LINE_A).sid)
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
        with self.license_ok():
            self.Message.receive(params)
            self.Message.receive(dict(params, MessageSid='SMinbound2', From='whatsapp:' + OTHER_PERSON,
                                      To='whatsapp:' + LINE_A))
        Revocation = self.env['connect.contact.revocation'].sudo()
        sms = Revocation.search([('external_id', '=', 'SMinbound1')])
        self.assertEqual((sms.source, sms.channel, sms.kind, sms.keyword, sms.line_e164),
                         ('twilio', 'sms', 'keyword', 'stop', LINE_A))
        self.assertEqual(sms.subject_commitment, self.subject(PERSON))
        self.assertEqual(Revocation.search([('external_id', '=', 'SMinbound2')]).channel, 'whatsapp')

    def test_client_send_keeps_the_refusal(self):
        with self.kill_switch(), self.carrier() as sent:
            with self.assertRaises(ContactRefused):
                self.text(PERSON, LINE_A, whatsapp=True)
            with self.assertRaises(ContactRefused) as caught:
                self.text(PERSON, LINE_A)
        self.assertNotIsInstance(caught.exception, ValidationError)
        self.assertFalse(sent)

    def test_action_retry_records_refusal(self):
        message = self.Message.create({
            'from_number': LINE_A, 'to_number': PERSON, 'body': 'Hello', 'status': 'failed'})
        settings = type(self.env['connect.settings'])
        with self.license_ok(), self.kill_switch(), self.carrier() as sent, \
                patch.object(settings, '_get_message_provider', return_value='twilio'):
            refused = self.refusal(message.action_retry)
        self.assertFalse(sent)
        self.assertEqual((refused['code'], refused['verdict'], refused['enforced']),
                         ('kill_switch', 'deny', True))
        row = self.decisions(id=refused['decision_id'])
        self.assertEqual((row.origin_key, row.code, row.verdict, row.enforced),
                         ('twilio', 'kill_switch', 'deny', True))
