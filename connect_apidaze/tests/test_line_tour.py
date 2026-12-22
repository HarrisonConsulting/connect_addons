"""A person with a Twilio row and an APIdaze row, in a real browser, on a fake carrier.

The Twilio line is the test bundle's loopback and its mint is patched. The APIdaze
line is real on the server and uses core's own transport in the browser. A test
cursor drops post-commit hooks, so the bus cannot deliver here: the test step hands
the browser what the server published. The answer step is the SIP phone answering: the first
fetch dials. Nothing here is heard, and no call leaves.
"""
from unittest.mock import patch

from odoo import api
from odoo.tests import HttpCase, new_test_user, tagged

from .fake_carrier import FakeCarrier
from .fixtures import BEARER, CALLER, DESTINATION, live_carrier, build_line


@tagged('post_install', '-at_install')
class TestLineTour(HttpCase):
    def setUp(self):
        super().setUp()
        live_carrier(self)
        if 'twilio' not in self.env['connect.user']._fields['originate_provider'].get_values(self.env):
            self.skipTest('Needs connect_twilio')
        self.person = new_test_user(self.env, login='apidaze_line_tour', name='Line Tour',
                                    groups='base.group_user,connect.group_user')
        self.config, self.endpoint = build_line(self.env, self.person, api_key='synthetic-tour')
        self.config.name = 'Tour plan'
        self.config._turn_on_dialing()
        self.desk = self.env['connect.tool'].create({'name': 'Desk', 'adapter': 'twilio', 'company_id': False})
        self.env['connect.user.tool'].create({
            'user_id': self.person.connect_user.id, 'tool_id': self.desk.id, 'use': 'voice', 'sequence': 1})
        self.env['ir.ui.menu'].with_user(self.person).load_web_menus('')
        self.told = []
        self.carrier = FakeCarrier().start()
        self.addCleanup(self.carrier.stop)
        self.scripts = []
        case = self
        ConnectUser = type(self.env['connect.user'])
        mint = ConnectUser.get_client_token

        @api.model
        def get_client_token(model, nonce=False):
            if model._get_phone_provider() == 'twilio':
                return {'token': 'loopback', 'outgoing_callerid': '+15550100', 'first_callflow': 'client'}
            return mint(model, nonce)

        @api.model
        def apidaze_tour_step(model, step):
            return case.tour_step(model.env, step)

        def sendone(_model, _target, kind, message):
            if kind == 'connect_call_state':
                case.told.append(message)

        for active in (
                patch.object(ConnectUser, 'get_client_token', get_client_token),
                patch.object(ConnectUser, 'apidaze_tour_step', apidaze_tour_step, create=True),
                patch.object(type(self.env['connect.apidaze.intent']), '_transaction', lambda model, fn: fn(model.env)),
                patch.object(type(self.env['bus.bus']), '_sendone', sendone)):
            active.start()
            self.addCleanup(active.stop)

    def tour_step(self, env, step):
        """Stands in for the carrier and the watchdog. Says what the browser would have heard."""
        intents = env['connect.apidaze.intent'].sudo()
        rec = intents.search([('user_id', '=', self.person.id)], order='id desc', limit=1)
        posts = len(self.carrier.sent('POST'))
        ready = True
        if step == 'first_call':
            ready = posts == 1 and rec.state == 'unknown'
        elif step == 'second_call':
            ready = posts == 2 and rec.state == 'unknown'
        elif step == 'answer':
            # The SIP phone answered, so the first fetch dials.
            self.scripts.append(intents._callback(
                self.config.id, BEARER, self.carrier.fetches()[0]))
        elif step == 'look':
            intents._poll_row(lambda inner: inner[intents._name].browse(rec.id))
        elif step == 'closed':
            ready = rec.state == 'completed'
        elif step == 'fenced':
            ready = rec.state == 'cancel_pending'
        told, self.told[:] = list(self.told), []
        return {'ready': ready, 'told': told}

    def test_a_call_on_the_bridge_line_from_the_panel(self):
        self.start_tour('/odoo', 'connect_apidaze_bridge_call_tour', login='apidaze_line_tour')
        posts = self.carrier.sent('POST')
        self.assertEqual(len(posts), 2)
        # The second call was hung up before its first fetch named it, so there is nothing to DELETE yet.
        self.assertEqual(len(self.carrier.sent('DELETE')), 1)
        self.assertIn('<dial ', self.scripts[0])
        intents = self.env['connect.apidaze.intent'].search([('user_id', '=', self.person.id)], order='id')
        self.assertEqual(intents.mapped('tool_id'), self.config.tool_id)
        self.assertEqual(intents.mapped('state'), ['completed', 'cancel_pending'])
        self.assertTrue(intents[1].stop)
        self.assertEqual(intents.mapped('destination'), [DESTINATION, DESTINATION])
        self.assertEqual(intents.mapped('caller'), [CALLER, CALLER])
