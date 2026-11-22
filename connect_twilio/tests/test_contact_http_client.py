# -*- coding: utf-8 -*-
from twilio.http.http_client import TwilioHttpClient

from odoo.tests import tagged

from ..tools.contact_http_client import ContactHttpClient, classify
from .common_contact import SID, TwilioContactCommon

API = 'https://api.twilio.com/2010-04-01/Accounts/%s' % SID
PERSON = '+12025550501'
LINE = '+12025550591'


@tagged('post_install', '-at_install')
class TestContactHttpClient(TwilioContactCommon):

    def setUp(self):
        super().setUp()
        self.http = ContactHttpClient(self.env, TwilioHttpClient())

    def post(self, path, data, base=API):
        return self.http.request('POST', base + path, data=data)

    def test_four_contact_resources_classified(self):
        self.assertEqual(classify('POST', API + '/Messages.json'), 'messages')
        self.assertEqual(classify('POST', API + '/Calls.json'), 'calls')
        self.assertEqual(classify('POST', API + '/Conferences/CF1/Participants.json'), 'participants')
        self.assertEqual(classify('POST', API + '/Calls/CA1.json'), 'call_update')
        self.assertEqual(classify('GET', API + '/Messages.json'), '')
        self.assertEqual(classify('POST', API + '/IncomingPhoneNumbers.json'), '')
        self.assertEqual(classify('POST', 'https://api.example.com/2010-04-01/Accounts/AC1/Messages.json'), '')
        client = self.client()
        self.assertIsInstance(client.http_client, ContactHttpClient)
        with self.carrier() as sent:
            client.messages.create(to=PERSON, from_=LINE, body='Hello')
        self.assertEqual(len(sent), 1)
        row = self.decisions(origin_key='twilio')[-1]
        self.assertEqual((row.path, row.channel, row.verdict, row.sender), ('fallback', 'sms', 'allow', LINE))

    def test_hangup_update_passes_with_no_decision(self):
        before = len(self.decisions())
        with self.carrier() as sent:
            self.post('/Calls/CA1.json', {'Status': 'completed'})
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(self.decisions()), before)

    def test_conversations_and_participant_update_pass_untouched(self):
        before = len(self.decisions())
        with self.carrier() as sent:
            self.post('/v1/Conversations/CH1/Participants', {'MessagingBinding.Address': PERSON},
                      base='https://conversations.twilio.com')
            self.post('/Conferences/CF1/Participants/CA1.json', {'Hold': 'true'})
        self.assertEqual(len(sent), 2)
        self.assertEqual(len(self.decisions()), before)

    def test_bare_dial_text_is_pstn(self):
        with self.carrier():
            self.post('/Calls.json', {'To': 'client:agent', 'From': LINE,
                                      'Twiml': '<Response><Dial> %s </Dial></Response>' % PERSON})
        row = self.decisions(origin_key='twilio')[-1]
        self.assertEqual((row.channel, row.path, row.subject_commitment), ('call', 'fallback', self.subject(PERSON)))

    def test_off_domain_sip_is_pstn(self):
        with self.carrier():
            self.post('/Calls.json', {'To': 'client:agent', 'From': LINE, 'Twiml': (
                '<Response><Dial><Sip>sip:bob@elsewhere.example.com</Sip></Dial></Response>')})
        rows = self.decisions(origin_key='twilio')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.subject_commitment, self.subject('sip:bob@elsewhere.example.com'))

    def test_client_app_and_tenant_sip_are_internal(self):
        domain = self.env['connect.twilio.domain'].sudo().with_context(no_twilio_create=True).create({
            'subdomain': 'contactgate', 'friendly_name': 'Contact gate'})
        self.assertEqual(domain.domain_name, 'contactgate.sip.twilio.com')
        before = len(self.decisions())
        with self.carrier() as sent:
            self.post('/Calls.json', {'To': 'client:agent', 'From': LINE, 'Url': 'https://example.com/a'})
            self.post('/Calls.json', {'To': 'sip:desk@contactgate.sip.twilio.com', 'From': LINE, 'Twiml': (
                '<Response><Dial><Client>agent</Client><Sip>sip:a@contactgate.sip.twilio.com</Sip>'
                '<Conference>room</Conference><Queue>q</Queue></Dial></Response>')})
        self.assertEqual(len(sent), 2)
        self.assertEqual(len(self.decisions()), before)

    def test_conference_add_fallback_observed(self):
        self.blacklist(PERSON)
        with self.carrier() as sent:
            self.post('/Conferences/CF1/Participants.json', {'To': PERSON, 'From': LINE})
        self.assertEqual(len(sent), 1)
        row = self.decisions(origin_key='twilio')[-1]
        self.assertEqual((row.path, row.verdict, row.would_verdict, row.code),
                         ('fallback', 'allow', 'deny', 'revocation_reach'))
        execution = self.env['connect.contact.execution'].sudo().search([('decision_id', '=', row.id)])
        self.assertEqual((execution.carrier, execution.resource), ('twilio', 'participants'))

    def test_unparsed_twiml_observed_not_blocked(self):
        with self.carrier() as sent, \
                self.assertLogs('odoo.addons.connect_twilio.tools.contact_http_client', level='ERROR'):
            self.post('/Calls.json', {'To': 'client:agent', 'From': LINE, 'Twiml': '<Response><Dial>'})
        self.assertEqual(len(sent), 1)
        row = self.decisions(origin_key='twilio')[-1]
        self.assertEqual((row.verdict, row.code, row.enforced), ('allow', 'twiml_unparsed', False))
