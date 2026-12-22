"""An administrator authenticates and goes: credentials, a number, a person, a ringing SIP phone.

The fake carrier answers the carrier's own connection test with an error the whole time, and every
test runs the real account check. Calling is turned on by Set up calling's last step and stays on.
"""
import re
from unittest.mock import patch
from xml.etree.ElementTree import fromstring

from odoo.tests import TransactionCase, new_test_user, tagged

from ..tools.policy import digest
from .fake_carrier import FakeCarrier
from .fixtures import DESTINATION, OTHER_CONFIG_NUMBER, live_carrier, script_fetch

KEY = 'synthetic-go-key'
SECRET = 'synthetic-go-secret'
PUBLIC = 'https://odoo.invalid'
ADMIN_SIP = 'admin5073@sip.connect.invalid'
PERSON_SIP = 'person5074@sip.connect.invalid'
LISTED = '+' + OTHER_CONFIG_NUMBER


@tagged('post_install', '-at_install')
class TestAuthenticateAndGo(TransactionCase):
    def setUp(self):
        super().setUp()
        live_carrier(self, account=False)
        self.company = self.env['res.company'].create({'name': 'Go company'})
        self.admin = new_test_user(self.env, login='go_admin', company_id=self.company.id,
                                   company_ids=[(6, 0, self.company.ids)],
                                   groups='base.group_user,base.group_system,connect.group_user')
        self.person = new_test_user(self.env, login='go_person', name='Go Person', company_id=self.company.id,
                                    company_ids=[(6, 0, self.company.ids)],
                                    groups='base.group_user,connect.group_user')
        self.env['ir.config_parameter'].sudo().set_param('connect.api_url', PUBLIC)
        self.intents = self.env['connect.apidaze.intent']
        for active in (
                patch.object(type(self.intents), '_transaction', lambda model, fn: fn(model.env)),):
            active.start()
            self.addCleanup(active.stop)
        self.carrier = FakeCarrier().start()
        self.addCleanup(self.carrier.stop)

    # The two screens, walked the way a person does
    def set_up_calling(self):
        """Settings key and secret, the account check, the line, the SIP phone, and calling on."""
        deck = self.deck_at_the_last_step()
        deck.action_finish()
        self.assertTrue(deck.finished)
        return deck.config_id

    def deck_at_the_last_step(self):
        Deck = self.env['connect.apidaze.onboarding'].with_user(self.admin).with_company(self.company)
        deck = Deck.create({'company_id': self.company.id, 'plan_name': 'Go plan', 'config_id': False})
        deck.write({'entered_by': 'customer', 'api_key_input': KEY, 'secret_input': SECRET})
        deck.action_continue()
        # The phone service sends calls elsewhere at first, so Connect asks before it changes that.
        self.assertEqual((deck.step, deck.step_notes['1']['state']), ('1', 'connection'))
        deck.write({'confirm_replace': True})
        deck.action_connect_script()
        self.assertEqual((deck.step, deck.step_notes['1']['state'], deck.step_notes['1']['status']), ('1', 'ok', 'checked'))
        deck.action_continue()
        deck.write({'caller_number_id': deck.config_id._number_rows().id})
        deck.action_continue()
        deck.write({'sip_address': ADMIN_SIP})
        deck.action_continue()
        self.assertFalse(deck.turn_on_words)
        return deck

    def add_person(self, config):
        Deck = self.env['connect.apidaze.person.onboarding'].with_user(self.admin).with_company(self.company)
        deck = Deck.create({'config_id': config.id, 'user_id': self.person.id})
        deck.action_continue()
        deck.write({'caller_number_id': config._number_rows().id})
        deck.action_continue()
        deck.write({'sip_address': PERSON_SIP})
        deck.action_continue()
        deck.action_finish()
        self.assertTrue(deck.finished)
        return deck

    def the_persons_call(self, config, key='g' * 43):
        settings = self.env['connect.settings'].with_user(self.person).with_company(self.company)
        return settings.originate_call(DESTINATION, idempotency_key=key)

    # The flow
    def test_credentials_to_a_ringing_seat_outbound(self):
        config = self.set_up_calling()
        self.assertTrue(config._dialing_on())
        self.add_person(config)
        self.assertTrue(config._dialing_on())
        self.carrier.requests.clear()
        self.assertEqual(self.the_persons_call(config)['state'], 'unknown')
        (post,) = self.carrier.sent('POST')
        self.assertEqual((post.body['type'], post.body['call_to']), ('sipaccount', PERSON_SIP))
        script = self.intents._callback(config.id, self.bearer(config), self.carrier.fetches()[0])
        dial = fromstring(script).find('./work/dial')
        self.assertEqual([(child.tag, child.text) for child in dial], [('number', DESTINATION[1:])])
        self.assertTrue(config._dialing_on())
        self.assertNotIn('externalscripts/test', [request.path for request in self.carrier.requests])

    def test_credentials_to_a_ringing_seat_inbound(self):
        config = self.set_up_calling()
        self.add_person(config)
        self.carrier.requests.clear()
        sid = self.carrier.receive(OTHER_CONFIG_NUMBER)
        # The first fetch is held, and the carrier's next one rings.
        held = self.intents._callback(config.id, self.bearer(config), script_fetch(sid, OTHER_CONFIG_NUMBER))
        self.assertNotIn('<dial', held)
        script = self.intents._callback(config.id, self.bearer(config), script_fetch(sid, OTHER_CONFIG_NUMBER))
        self.assertEqual([(child.tag, child.text) for child in fromstring(script).find('./work/dial')],
                         [('sipaccount', PERSON_SIP)])
        self.assertEqual(self.env['connect.apidaze.inbound'].search([('sid', '=', sid)]).user_id, self.person)

    def test_the_last_step_asks_the_carrier_once_and_showing_it_asks_nothing(self):
        deck = self.deck_at_the_last_step()
        self.carrier.requests.clear()
        deck.invalidate_recordset()
        self.assertFalse(deck.turn_on_words)
        self.assertEqual(self.carrier.requests, [])
        deck.action_finish()
        reads = [request.path for request in self.carrier.requests if request.path.endswith('validates')]
        self.assertEqual(len(reads), 1)
        self.assertTrue(deck.finished)

    def test_a_failing_carrier_self_test_never_turns_calling_off(self):
        config = self.set_up_calling()
        self.add_person(config)
        self.carrier.requests.clear()
        crons = self.env['ir.cron'].search([('id', 'in', self.env['ir.model.data'].search([
            ('module', '=', 'connect_apidaze'), ('model', '=', 'ir.cron')]).mapped('res_id'))])
        self.assertTrue(crons)
        for cron in crons:
            (method,) = re.findall(r'model\.(\w+)\(\)', cron.code)
            getattr(self.env[cron.model_name], method)()
        self.assertEqual(config._check_account()[0], 'ok')
        self.assertEqual(config.action_check_account()['params']['type'], 'success')
        self.carrier.account_errors = {'validates': ('http_error', 500)}
        self.assertEqual(config._check_account()[0], 'refused')
        self.assertEqual(config.action_check_account()['params']['type'], 'danger')
        config.invalidate_recordset()
        self.assertTrue(config.dial_enabled and config._dialing_on())
        self.assertNotIn('externalscripts/test', [request.path for request in self.carrier.requests])

    def test_no_cron_or_method_turns_calling_off(self):
        names = {name for cron in self.env['ir.cron'].search([('model_id.model', 'like', 'connect.apidaze%')])
                 for name in re.findall(r'model\.(\w+)\(\)', cron.code)}
        self.assertFalse({'_cron_health_check', '_cron_close_bench'} & names)
        self.assertNotIn('connect.apidaze.health', self.env.registry)
        self.assertNotIn('connect.apidaze.control', self.env.registry)
        config = self.set_up_calling()
        for retired in ('_dial_off', '_health_ok', '_account_check', '_cron_health_check'):
            self.assertFalse(hasattr(config, retired), retired)
        self.assertTrue(hasattr(config, 'action_turn_off_calling'))

    def bearer(self, config):
        """The bearer the carrier now holds for this plan, read off the script it was told to fetch."""
        row = next(row for row in self.carrier.scripts if ('/%d/' % config.id) in row['url'])
        bearer = row['url'].rsplit('/', 1)[-1]
        self.assertEqual(digest(bearer), config.sudo().callback_hash)
        return bearer
