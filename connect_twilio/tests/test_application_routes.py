"""The TwiML applications Connect ships answer Twilio, whichever optional modules are installed."""
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree

from twilio.request_validator import RequestValidator

from odoo import api
from odoo.addons.connect.system_parameters import set_system_param
from odoo.exceptions import AccessError, ValidationError
from odoo.service.model import get_public_method
from odoo.tests import HttpCase, new_test_user, tagged

from ..models.domain import Domain
from .common import fixture_number

OUTSIDE = fixture_number(81)
LINE = fixture_number(82)


@tagged('post_install', '-at_install')
class TestApplicationRoutes(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.account, cls.token = 'AC' + uuid4().hex, uuid4().hex
        settings = cls.env['connect.settings'].sudo()
        for key, value in (('twilio_signature_mode', 'token'), ('twilio_auto_sync', False),
                           ('account_sid', cls.account), ('auth_token', cls.token),
                           ('twilio_verify_requests', True)):
            settings.set_param(key, value)
        set_system_param(cls.env, 'connect.api_url', 'https://calls.example.org/')
        settings.invalidate_model(['api_url'])
        cls.apps = cls.env['connect.twilio.twiml']
        cls.domain = cls.env['connect.twilio.domain'].with_context(no_twilio_create=True).create(
            {'friendly_name': 'application-routes', 'subdomain': 'applicationroutes'})
        login = new_test_user(cls.env, login='application-routes')
        cls.person = cls.env['connect.user'].with_context(no_clear_cache=True, no_twilio_create=True).create({
            'user': login.id, 'username': 'applicationroutes', 'domain': cls.domain.id,
            'sip_enabled': False, 'client_enabled': False})
        callers = cls.env['connect.twilio.outgoing_callerid']
        callers.search([('is_default', '=', True)]).is_default = False
        callers.create({'friendly_name': 'Main', 'number': LINE, 'callerid_type': 'number', 'is_default': True})

    def setUp(self):
        super().setUp()
        # connect_website replaces this method with one of its own. Without it, this one answers.
        self.startPatcher(patch.object(
            type(self.env['connect.twilio.domain']), 'route_call', Domain.__dict__['route_call']))

    def _answer(self, app, **form):
        """The markup APP returns to a signed request, through the public route."""
        url = self.base_url() + '/twilio/webhook/twiml/%s' % app.id
        form = {'AccountSid': self.account, 'CallSid': 'CA' + uuid4().hex, 'CallStatus': 'ringing',
                'Direction': 'inbound', 'ApiVersion': '2010-04-01', **form}
        signature = RequestValidator(self.token).compute_signature(url.replace('http:', 'https:'), form)
        response = self.url_open(url, data=form, headers={'X-Twilio-Signature': signature})
        self.assertEqual(response.status_code, 200, '%s: %s' % (app.name, response.text[:200]))
        markup = ElementTree.fromstring(response.text)
        self.assertEqual(markup.tag, 'Response')
        return markup

    def _check_dials_outside(self, markup):
        dial = markup.find('Dial')
        self.assertIsNotNone(dial, ElementTree.tostring(markup))
        self.assertEqual(dial.attrib['callerId'], LINE)
        self.assertEqual(dial.find('Number').text, OUTSIDE)

    def _from_desk_phone(self):
        phone = 'sip:%s@applicationroutes.sip.twilio.com' % self.person.username
        called = 'sip:%s@applicationroutes.sip.twilio.com' % OUTSIDE
        return {'From': phone, 'Caller': phone, 'To': called, 'Called': called}

    def test_every_application_connect_ships_answers(self):
        shipped = self.env['ir.model.data'].sudo().search(
            [('model', '=', 'connect.twilio.twiml'), ('module', '=like', 'connect%')])
        apps = self.apps.browse(shipped.mapped('res_id')).exists() | self.domain.get_domain_app()
        self.assertIn(('connect.twilio.domain', 'route_call'), [(app.model, app.method) for app in apps])
        for app in apps:
            with self.subTest(app=app.name):
                app._check_syntax()
                self._answer(app, **self._from_desk_phone())

    def test_a_desk_phone_reaches_an_outside_number(self):
        self._check_dials_outside(self._answer(self.domain.application, **self._from_desk_phone()))

    def test_the_browser_phone_reaches_an_outside_number(self):
        app = self.person.application if self.person.application.sid else self.person.domain.application
        caller = 'client:' + self.person.get_client_identity()
        self._check_dials_outside(self._answer(
            app, **{'From': caller, 'Caller': caller, 'To': OUTSIDE, 'Called': ''}))

    def test_an_administrator_cannot_choose_another_private_method(self):
        @api.private
        def hidden(self, request, params=None):
            return '<Response/>'

        kind = type(self.env['connect.twilio.domain'])
        with patch.object(kind, 'hidden', hidden, create=True), self.assertRaises(ValidationError):
            self.apps.create({'name': 'Hidden', 'code_type': 'model_method',
                              'model': 'connect.twilio.domain', 'method': 'hidden'})
        for model, method in (('connect.twilio.number', 'route_call'), ('connect.twilio.domain', '_domain_account'),
                              ('res.users', 'search')):
            with self.subTest(method=method), self.assertRaises(ValidationError):
                self.apps.create({'name': 'Other', 'code_type': 'model_method', 'model': model, 'method': method})

    def test_the_routing_method_stays_closed_to_remote_calls(self):
        with self.assertRaises(AccessError):
            get_public_method(self.env['connect.twilio.domain'], 'route_call')
