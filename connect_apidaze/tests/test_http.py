"""Real Odoo HTTP dispatch tests; no provider requests or credential reads."""
from unittest.mock import PropertyMock, patch
from urllib.parse import urlencode
from uuid import uuid4
from xml.etree.ElementTree import fromstring

from werkzeug.wrappers import Request

from odoo.tests import HttpCase, new_test_user, tagged
from ..tools.policy import SCRIPT_GETS_PER_MINUTE, STAGE_FETCHES, xml
from .fake_carrier import FLOOD_FETCHES, FakeCarrier
from .fixtures import BEARER, DESTINATION, OTHER_CONFIG_NUMBER, SEAT, live_carrier, build_line, script_fetch


@tagged('post_install', '-at_install')
class CallbackHTTPCase(HttpCase):
    """Real dispatch to the real callback. Where a carrier is involved, it is the fake."""

    def setUp(self):
        super().setUp()
        live_carrier(self)
        self.user = new_test_user(self.env, login='callback_http_agent',
                                  groups='base.group_user,connect.group_user')
        self.config, self.endpoint = build_line(self.env, self.user)
        self.config._turn_on_dialing()
        self.intents = self.env['connect.apidaze.intent']
        self.key = 'k' * 43
        for active in (
                patch.object(type(self.intents), '_transaction', lambda model, fn: fn(model.env)),):
            active.start()
            self.addCleanup(active.stop)

    def carrier(self, mode='default'):
        carrier = FakeCarrier(mode).start()
        self.addCleanup(carrier.stop)
        self.env['connect.settings'].with_user(self.user).originate_call(DESTINATION, idempotency_key=self.key)
        return carrier

    def intent(self):
        return self.intents.search([('key', '=', self.key)])

    def fetch(self, params, bearer=BEARER):
        # The route sees the address a proxy would have shown it, which is https. The test server is plain http.
        https = patch.object(Request, 'base_url', new_callable=PropertyMock,
                             return_value='https://connect.invalid/connect_apidaze/xml/%d/%s' % (self.config.id, bearer))
        with https:
            response = self.url_open('/connect_apidaze/xml/%d/%s?%s' % (self.config.id, bearer, urlencode(params)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        return response.text


@tagged('post_install', '-at_install')
class TestCallbackHTTP(CallbackHTTPCase):
    def test_get_only_and_input_guards(self):
        path = '/connect_apidaze/xml/2147483647/' + 'b' * 43
        model = type(self.env['connect.apidaze.intent'])
        with patch.object(model, '_callback', return_value=xml()) as callback:
            response = self.url_open(path + '?session_id=x&destination_number=' + 'n' * 43)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.text, xml())
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(callback.call_count, 1)
            callback.reset_mock()
            for query in ('?session_id=x&session_id=y', '?x=' + 'x' * 513,
                          '?' + '&'.join('k%s=v' % n for n in range(25)),
                          '?x=' + 'x' * 8193):
                response = self.url_open(path + query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.text, xml())
            callback.assert_not_called()
            response = self.url_open(path, data={'session_id': 'x'})
            self.assertIn(response.status_code, (400, 403, 405))
            callback.assert_not_called()

    def test_fault_returns_terminal_xml(self):
        model = type(self.env['connect.apidaze.intent'])
        with patch.object(model, '_callback', side_effect=RuntimeError('sensitive')):
            response = self.url_open('/connect_apidaze/xml/2147483647/' + 'b' * 43
                                     + '?session_id=x&destination_number=' + 'n' * 43)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, xml())
        self.assertEqual(response.headers['Cache-Control'], 'no-store')

    def test_real_bad_bearer_returns_only_hangup(self):
        response = self.url_open('/connect_apidaze/xml/2147483647/' + 'x' * 43
                                 + '?session_id=11111111-1111-4111-8111-111111111111'
                                 + '&destination_number=' + 'n' * 43)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, xml())

    def test_a_flood_dials_once_with_a_bounded_cost(self):
        carrier = self.carrier('flood')
        scripts = [self.fetch(params) for params in carrier.fetches()]
        self.assertEqual(len(scripts), FLOOD_FETCHES)
        # The first fetch is answered by the SIP phone and dials. The call is then spent, so the rest are hung up
        # on, and nothing after the first costs the carrier a request.
        self.assertIn('<dial ', scripts[0])
        self.assertEqual(sum('<dial' in script for script in scripts), 1)
        self.assertEqual(set(scripts[1:]), {xml()})
        self.assertEqual(len(carrier.sent('GET')), 1)
        self.assertEqual(self.intent().state, 'dialing')

    def test_a_flood_the_carrier_cannot_answer_is_bounded_and_fails_closed(self):
        carrier = self.carrier('non_json')
        first = carrier.fetches()[0]
        for _unused in range(10):
            self.assertEqual(self.fetch(first), xml())
        self.assertEqual(len(carrier.sent('GET')), STAGE_FETCHES)
        self.assertFalse(self.intent().consumed)

    def test_a_flood_past_the_rate_limit_asks_the_carrier_nothing(self):
        carrier = self.carrier()
        minute = patch('odoo.addons.connect_apidaze.models.config.time.time', return_value=1000000 * 60)
        with minute:
            self.env.cr.execute('UPDATE connect_apidaze_config SET script_get_count=%s, script_get_minute=%s '
                                'WHERE id=%s', [SCRIPT_GETS_PER_MINUTE, 1000000, self.config.id])
            for _unused in range(5):
                self.assertEqual(self.fetch(carrier.fetches()[0]), xml())
        self.assertFalse(carrier.sent('GET'))

    def test_a_forged_session_hangs_up_and_attaches_nothing(self):
        carrier = self.carrier('forged_session')
        (forged,) = carrier.fetches()
        self.assertEqual(self.fetch(forged), xml())
        self.assertFalse(self.intent().sid)
        self.assertEqual(self.intent().state, 'unknown')
        self.assertEqual([r.path for r in carrier.sent('GET')], ['calls/' + forged['session_id']])

    def test_a_session_for_a_call_on_another_nonce_hangs_up(self):
        carrier = self.carrier()
        self.assertEqual(self.fetch(script_fetch(carrier.last_sid, 'n' * 43)), xml())
        self.assertFalse(carrier.sent('GET'))

    def test_get_failure_modes_all_hang_up_and_none_dial(self):
        for mode in ('non_json', 'absent_before_ready', 'unreachable'):
            with self.subTest(mode=mode):
                self.key = (mode + 'k' * 43)[:43]
                carrier = self.carrier(mode)
                fetch = (carrier.fetches() or [script_fetch(str(uuid4()), 'n' * 43)])[0]
                self.assertEqual(self.fetch(fetch), xml())
                self.assertFalse(self.intent().sid)
                self.assertFalse(self.intent().consumed)
                self.intent().write({'state': 'completed'})

    def test_input_that_is_not_a_token_is_a_bare_hangup_and_counts_nothing(self):
        carrier = self.carrier()
        first = carrier.fetches()[0]
        for params in (dict(first, destination_number='+12025555073'), dict(first, destination_number='short'),
                       {'session_id': first['session_id']}, {'destination_number': first['destination_number']}, {}):
            self.assertEqual(self.fetch(params), xml())
        self.assertFalse(carrier.sent('GET'))
        self.assertFalse(self.intent().verification_attempts)
        self.env.cr.execute('SELECT script_get_count FROM connect_apidaze_config WHERE id=%s', [self.config.id])
        self.assertFalse(self.env.cr.fetchone()[0])

    def test_a_bad_bearer_and_a_bad_nonce_ask_the_carrier_nothing(self):
        carrier = self.carrier()
        first = carrier.fetches()[0]
        self.assertEqual(self.fetch(first, bearer='x' * 43), xml())
        self.assertEqual(self.fetch(dict(first, destination_number='short')), xml())
        self.assertFalse(carrier.sent('GET'))

    def incoming(self):
        carrier = self.carrier()
        self.numbers = self.env['connect.apidaze.number']
        self.numbers._apply_listed(self.config, ['+' + OTHER_CONFIG_NUMBER])
        self.numbers.search([('config_id', '=', self.config.id)]).user_ids = self.user
        self.intents.search([('key', '=', self.key)]).write({'state': 'completed'})
        return carrier, carrier.receive(OTHER_CONFIG_NUMBER)

    def test_an_incoming_fetch_rings_the_sip_phone_and_asks_the_carrier_once(self):
        carrier, sid = self.incoming()
        gets = len(carrier.sent('GET'))
        held = self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER))
        self.assertIn('<wait>', held)
        self.assertNotIn('<dial', held)
        self.assertEqual(len(carrier.sent('GET')), gets)
        script = self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER))
        self.assertIn('<dial ', script)
        self.assertIn('<sipaccount>%s</sipaccount>' % SEAT, script)
        self.assertNotIn('<record', script)
        self.assertEqual(len(carrier.sent('GET')), gets + 1)
        self.assertEqual(self.env['connect.apidaze.inbound'].search_count([('sid', '=', sid)]), 1)
        self.assertEqual(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER)), xml())
        self.assertEqual(len(carrier.sent('GET')), gets + 1)

    def test_an_incoming_fetch_is_verified_before_it_rings(self):
        carrier, sid = self.incoming()
        # A session the carrier never had is held like any first fetch, and its next fetch reads absent and is
        # refused: nobody is rung.
        stranger = script_fetch(str(uuid4()), OTHER_CONFIG_NUMBER)
        script = self.fetch(stranger)
        self.assertIn('<wait>', script)
        self.assertNotIn('<dial', script)
        self.assertEqual(self.fetch(stranger), xml())
        self.assertEqual(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER), bearer='x' * 43), xml())
        self.assertFalse(self.env['connect.apidaze.inbound'].search_count([('sid', '=', sid)]))
        self.assertIn('<wait>', self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER)))
        script = self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER))
        self.assertIn('<sipaccount>%s</sipaccount>' % SEAT, script)
        self.assertEqual(self.fetch(script_fetch(sid, OTHER_CONFIG_NUMBER)), xml())
        self.assertEqual(self.env['connect.apidaze.inbound'].search_count([('sid', '=', sid)]), 1)

    def test_a_real_fetch_dials_and_a_claimed_ending_after_it_hangs_up(self):
        carrier = self.carrier()
        first = carrier.fetches()[0]
        self.assertIn('<dial ', self.fetch(first))
        self.assertEqual(self.fetch(dict(first, bridge_status='SUCCESS')), xml())
        self.assertEqual(self.intent().untrusted_ending, 'SUCCESS')
        self.assertEqual(self.intent().state, 'dialing')


@tagged('post_install', '-at_install')
class TestStoredRouteHTTP(CallbackHTTPCase):
    """A fault while answering a fetch serves the called number's stored route through the real route."""

    def setUp(self):
        super().setUp()
        numbers = self.env['connect.apidaze.number']
        numbers._apply_listed(self.config, ['+' + OTHER_CONFIG_NUMBER])
        self.number = numbers.search([('config_id', '=', self.config.id)])
        self.number.user_ids = self.user

    def faulty(self, params, bearer=BEARER):
        with patch.object(type(self.env['connect.apidaze.intent']), '_callback', side_effect=RuntimeError('fault')):
            return self.fetch(params, bearer=bearer)

    def work(self, script):
        return [(child.tag, child.text) for child in fromstring(script).find('work')]

    def test_a_fault_serves_the_stored_route(self):
        self.assertEqual(self.number.stored_route['seats'], [SEAT])
        sid = str(uuid4())
        script = self.faulty(script_fetch(sid, OTHER_CONFIG_NUMBER))
        dial = fromstring(script).find('work').find('dial')
        self.assertEqual(self.work(script), [('dial', None)])
        self.assertEqual([(child.tag, child.text) for child in dial], [('sipaccount', SEAT)])
        self.assertEqual(dial.attrib['caller-id-number'], OTHER_CONFIG_NUMBER)
        # While the fault lasts, a dial nobody took takes a message and any other ending hangs up.
        message = self.faulty(script_fetch(sid, OTHER_CONFIG_NUMBER, bridge_status='NO_ANSWER'))
        self.assertEqual([tag for tag, _text in self.work(message)], ['answer', 'speak', 'record', 'hangup'])
        self.assertEqual(self.faulty(script_fetch(sid, OTHER_CONFIG_NUMBER, bridge_status='SUCCESS')), xml())
        # The call is marked as the stored route's and closed. It waits for the history only because it took a
        # message, which its number's person then hears.
        row = self.env['connect.apidaze.inbound'].search([('sid', '=', sid)])
        self.assertEqual((row.state, row.ending, row.ledger_done, row.voicemail, row.user_id),
                         ('closed', 'stored', False, True, self.user))

    def test_a_fault_with_a_bad_bearer_still_hangs_up(self):
        sid = str(uuid4())
        for params, bearer in ((script_fetch(sid, OTHER_CONFIG_NUMBER), 'c' * 43),
                               (script_fetch(sid, 'n' * 43), BEARER),
                               (script_fetch('not-a-call', OTHER_CONFIG_NUMBER), BEARER),
                               (script_fetch(sid, OTHER_CONFIG_NUMBER, connect_join='j' * 43), BEARER),
                               (script_fetch(sid, '+12025550123'), BEARER)):
            with self.subTest(params=params, bearer=bearer):
                self.assertEqual(self.faulty(params, bearer=bearer), xml())
