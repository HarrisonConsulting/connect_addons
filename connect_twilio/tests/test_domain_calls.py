# -*- coding: utf-8 -*-
"""A SIP domain: its addresses, where its calls go, and its removal."""

from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger

from .common import TwilioTestCommon, fixture_number

HELLO = '<Response><Say>Hello</Say></Response>'


@tagged('at_install', '-post_install')
class TestDomainCalls(TwilioTestCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].create({
            'friendly_name': 'Domain calls', 'subdomain': 'domaincalls'})
        cls.employee = cls._create_connect_user(
            'domaincaller', username='domaincaller', domain=cls.domain.id, client_enabled=True)
        cls.env['connect.twilio.outgoing_callerid'].search([('is_default', '=', True)]).is_default = False
        cls.outside = fixture_number(1)

    def _caller_id(self):
        return self.env['connect.twilio.outgoing_callerid'].create({
            'friendly_name': 'Default', 'number': fixture_number(2), 'callerid_type': 'number', 'is_default': True})

    def _exten(self, number):
        return self.env['connect.twilio.exten'].create({
            'number': number, 'dst': 'connect.user,%s' % self.employee.id})

    def _call(self, dialled):
        called = 'sip:%s@domaincalls.sip.twilio.com' % dialled
        with patch.object(type(self.env['connect.call']), 'on_call_status'):
            return str(self.domain.route_call({
                'To': called, 'Called': called, 'Caller': 'sip:domaincaller@domaincalls.sip.twilio.com',
                'CallSid': 'CA_domain', 'CallStatus': 'ringing', 'Direction': 'inbound'}))

    def test_a_domain_has_an_address_at_every_edge(self):
        self.assertEqual(self.domain.domain_name, 'domaincalls.sip.twilio.com')
        edges = self.domain.edge_domains.splitlines()
        self.assertIn('domaincalls.sip.ashburn.twilio.com', edges)
        self.assertNotIn('domaincalls.sip.roaming.twilio.com', edges)

    def test_an_extension_answers_its_own_number(self):
        exten = self._exten('871100')
        with patch.object(type(exten), 'render', return_value=HELLO) as render:
            self.assertEqual(self._call('871100'), HELLO)
        render.assert_called_once()

    @mute_logger('odoo.addons.connect_twilio.models.domain')
    def test_two_patterns_for_one_number_are_refused(self):
        self.env['connect.twilio.exten'].create([{'number': '87220.'}, {'number': '8722.0'}])
        self.assertIn('Multiple extensions', self._call('872200'))

    def test_an_unknown_extension_says_so(self):
        self.assertIn('Extension not found', self._call('873399'))

    def test_an_outside_number_is_dialled_with_the_caller_id(self):
        caller_id = self._caller_id()
        spoken = self._call(self.outside)
        self.assertIn('>%s</Number>' % self.outside, spoken)
        self.assertIn('callerId="%s"' % caller_id.number, spoken)

    def test_an_outside_call_is_recorded_when_the_line_is(self):
        self._caller_id()
        Settings = type(self.env['connect.settings'])
        for recorded in (True, False):
            with patch.object(Settings, 'calls_are_recorded', return_value=recorded):
                self.assertEqual('record="record-from-answer"' in self._call(self.outside), recorded)

    def test_an_outside_call_needs_a_caller_id(self):
        self.assertIn('default number for caller ID', self._call(self.outside))

    def test_a_protected_domain_stays(self):
        domain = self.env['connect.twilio.domain'].create({'friendly_name': 'Kept', 'subdomain': 'keptdomain'})
        with self.assertRaisesRegex(ValidationError, 'delete protection'):
            domain.unlink()
        domain.delete_protection = False
        domain.unlink()
        self.assertFalse(domain.exists())

    def test_the_built_in_handler_is_made_again_when_it_is_missing(self):
        Domain = self.env['connect.twilio.domain']
        shipped = Domain.get_domain_app()
        self.assertEqual(Domain.get_domain_app(), shipped)
        shipped.code_type = 'twiml'
        made = Domain.get_domain_app()
        self.assertNotEqual(made, shipped)
        self.assertEqual((made.code_type, made.model, made.method), ('model_method', Domain._name, 'route_call'))
