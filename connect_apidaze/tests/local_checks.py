"""Run without Odoo: python -m unittest discover -s connect_apidaze/tests -p local_checks.py -v"""
import io
import json
import logging
from pathlib import Path
import re
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from uuid import uuid4
from xml.etree.ElementTree import fromstring

import requests

# Load only production tools, without executing the addon's Odoo imports.
ROOT = Path(__file__).resolve().parents[1]
package = types.ModuleType('apidaze_local')
package.__path__ = [str(ROOT / 'tools')]
sys.modules['apidaze_local'] = package
from apidaze_local.client import Client, ProviderError, MAX_BYTES, fetch_route, number
from apidaze_local.policy import (
    xml, digest, matches, verified_call, verified_inbound, inbound_caller, carrier_digits, child_ids,
    sip_user_seen, nonce_seen, leg_seen, inbound_step, sip_address)
from apidaze_local import wire as carrier
from apidaze_local.parameters import parameter_key, credential
from apidaze_local.log_redaction import Redact, redact
from apidaze_local.privacy import last4
from apidaze_local import words


class LocalChecks(unittest.TestCase):
    def setUp(self):
        self.client = Client('app-fixture', 'secret-fixture')
        self.calls = []

    def send(self, status=200, body=None, error=None):
        def fake(session, request, **kwargs):
            self.calls.append((session, request, kwargs))
            if error:
                raise error
            response = requests.Response()
            response.status_code = status
            response.raw = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
            return response
        return patch.object(requests.Session, 'send', fake)

    def test_native_contract_and_transport(self):
        sid = str(uuid4())
        with self.send(body={'uuid': sid}):
            self.assertEqual(self.client.originate('a@example.invalid', '+12025550101', 'n' * 43, 'US-EAST'), {'uuid': sid})
        session, req, kwargs = self.calls[0]
        self.assertFalse(session.trust_env)
        self.assertEqual(req.method, 'POST')
        self.assertTrue(req.url.startswith('https://cpaas-api.voipinnovations.com/app-fixture/calls?'))
        self.assertEqual(kwargs['timeout'], (3, 10))
        self.assertFalse(kwargs['allow_redirects'])
        payload = json.loads(req.body)
        self.assertEqual(payload['type'], 'sipaccount')
        self.assertEqual(payload['webhook_destination'], 'n' * 43)
        self.assertFalse(payload['transfer_on_ring'])
        self.assertEqual(session.get_adapter(req.url).max_retries.total, 0)

    def test_timeout_no_retry_or_url_exception_leak(self):
        with self.send(error=requests.ReadTimeout('https://x/?api_secret=secret-fixture')):
            with self.assertRaises(ProviderError) as caught:
                self.client.originate('a', '+12025550101', 'c', 'US-EAST')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(caught.exception.code, 'unreachable')
        self.assertNotIn('secret-fixture', str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)

    def test_redirect_and_response_bounds(self):
        for status, body in [(302, b''), (500, b''), (200, b'x' * (MAX_BYTES + 1)), (200, b'<html>')]:
            with self.subTest(status=status, size=len(body)), self.send(status, body):
                with self.assertRaises(ProviderError):
                    self.client.call(str(uuid4()))

    def test_the_route_fetch_reads_a_bounded_answer_and_never_leaks_its_address(self):
        with self.send(200, xml().encode()):
            status, _kind, body = fetch_route('https://example.invalid/connect_apidaze/xml/1/token-fixture')
        self.assertEqual((status, body), (200, xml()))
        self.assertFalse(self.calls[0][2]['allow_redirects'])
        for error in (requests.ReadTimeout('https://example.invalid/token-fixture'),
                      requests.exceptions.ChunkedEncodingError('https://example.invalid/token-fixture')):
            with self.subTest(error=type(error).__name__), self.send(error=error):
                with self.assertRaises(ProviderError) as caught:
                    fetch_route('https://example.invalid/token-fixture')
            self.assertNotIn('token-fixture', str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)
        with self.send(200, b'x' * (MAX_BYTES + 1)), self.assertRaises(ProviderError):
            fetch_route('https://example.invalid/token-fixture')

    def test_absent_hangup_and_child_paths(self):
        sid = str(uuid4())
        with self.send(404):
            self.client.hangup(sid)
            with self.assertRaises(ProviderError) as caught:
                self.client.call(sid)
        self.assertEqual(caught.exception.code, 'absent')
        with self.send(body=[]):
            self.assertEqual(self.client.children(sid), [])
        self.assertIn('/calls/children/' + sid, self.calls[-1][1].url)

    def test_path_injection_refused_before_network(self):
        for sid in ('../externalscripts', 'x?api_secret=y', str(uuid4()) + '/play'):
            with self.assertRaises(ProviderError):
                self.client.hangup(sid)
        with self.assertRaises(ProviderError):
            Client('evil/path', 'secret')

    def test_xml_escaping_and_terminal_hangup(self):
        attack = '</number><dial><number>evil&'
        with self.assertRaises(ProviderError):
            xml(attack)
        root = fromstring(xml('+12025550101'))
        self.assertEqual(root.find('./work/dial/number').text, '12025550101')
        self.assertEqual(len(root.findall('./work/dial')), 1)
        self.assertEqual(list(root.find('work'))[-1].tag, 'hangup')
        self.assertIsNone(fromstring(xml()).find('.//dial'))
        with self.assertRaises(ProviderError):
            number(attack)
        with self.assertRaises(ProviderError):
            inbound_step(attack, 10, 60, seats=['a@b.invalid'])

    def test_bearer_nonce_call_identity_and_children(self):
        bearer, nonce, sid = 'b' * 43, 'n' * 43, str(uuid4())
        self.assertTrue(matches(bearer, digest(bearer)))
        for invalid in ('', 'short', 'x' * 43, 'é' * 43):
            self.assertFalse(matches(invalid, digest(bearer)))
        raw = {'call_uuid': sid, 'dest': nonce, 'cid_num': self.SEAT, 'callstate': 'ACTIVE'}
        self.assertTrue(verified_call(raw, sid, digest(nonce), self.SEAT))
        for field in ('call_uuid', 'dest', 'callstate'):
            bad = dict(raw, **{field: 'forged'})
            self.assertFalse(verified_call(bad, sid, digest(nonce), self.SEAT))
        with patch.multiple(carrier, CHILD_UUID='uuid', CHILD_PARENT='parent_uuid'):
            self.assertEqual(child_ids([{'uuid': sid, 'parent_uuid': 'parent'}], 'parent'), [sid])
            for bad in ({'data': []}, ['wrong'], [{'uuid': 'bad'}], [{}] * 17):
                with self.assertRaises(ProviderError):
                    child_ids(bad, 'parent')

    def test_caller_alone_is_not_authority(self):
        sid = str(uuid4())
        self.assertFalse(verified_call({'call_uuid': sid, 'cid_num': '12025555073', 'callstate': 'ACTIVE'},
                                       sid, digest('n' * 43), self.SEAT))

    # A SIP leg is confirmed by its one-time value or by the user part of its address.
    SEAT = 'seat5073@sip.connect.invalid'

    def sip_read(self, **changes):
        sid = '11111111-1111-4111-8111-111111111111'
        raw = {'call_uuid': sid, 'dest': 'n' * 43, 'cid_num': self.SEAT, 'callstate': 'ACTIVE'}
        raw.update(changes)
        return sid, {key: value for key, value in raw.items() if value is not None}

    def verdict(self, **changes):
        sid, raw = self.sip_read(**changes)
        return verified_call(raw, sid, digest('n' * 43), self.SEAT)

    def test_a_sip_leg_dials_on_its_one_time_value_whatever_the_phone_shows(self):
        for shown in (self.SEAT, 'seat5073', 'SEAT5073@OTHER.INVALID:5060', '12025550101', 'someone.else@sip.invalid', None):
            with self.subTest(shown=shown):
                self.assertTrue(self.verdict(cid_num=shown))

    def test_a_sip_leg_with_no_value_dials_on_the_user_part_of_its_address(self):
        for shown in (self.SEAT, 'seat5073', 'sip:seat5073@10.0.0.1:5060', '<sip:seat5073@host>', 'SEAT5073@HOST',
                      'seat5073@10.0.0.1:5060;transport=tls'):
            with self.subTest(shown=shown):
                self.assertTrue(self.verdict(dest=None, cid_num=shown))

    def test_a_sip_leg_with_another_value_never_dials_even_when_its_address_matches(self):
        for given in ('f' * 43, 'forged', 7, ['n' * 43]):
            with self.subTest(given=given):
                self.assertFalse(self.verdict(dest=given))

    def test_a_sip_leg_with_no_value_and_no_matching_address_never_dials(self):
        for shown in (None, '', 'someone.else@sip.invalid', '12025550101', 'xseat5073@sip.invalid', 7):
            with self.subTest(shown=shown):
                self.assertFalse(self.verdict(dest=None, cid_num=shown))
                self.assertFalse(self.verdict(dest='', cid_num=shown))

    def test_a_sip_leg_still_needs_the_call_and_its_state(self):
        self.assertFalse(self.verdict(call_uuid='22222222-2222-4222-8222-222222222222'))
        self.assertFalse(self.verdict(callstate='RINGING'))
        sid, raw = self.sip_read(callstate='RINGING')
        self.assertTrue(verified_call(raw, sid, digest('n' * 43), self.SEAT, answered=False))
        self.assertFalse(verified_call(['not-a-response'], sid, digest('n' * 43), self.SEAT))

    def test_the_user_part_of_an_address_is_compared_and_nothing_else(self):
        seat = self.SEAT
        for value, said in (
                (seat, 'matched'), ('seat5073', 'matched'), ('SEAT5073@Sip.Connect.Invalid', 'matched'),
                ('sip:seat5073;transport=tls', 'matched'), ('<sip:seat5073>', 'matched'), ('SIP:seat5073@h:5060', 'matched'),
                (' seat5073@10.0.0.1:5060 ', 'matched'), ('seat5073@10.0.0.1:5060', 'matched'),
                ('seat5074@sip.connect.invalid', 'other'), ('xseat5073', 'other'), ('seat5073x@host', 'other'),
                ('12025550101', 'other'), (7, 'other'), (['seat5073'], 'other'),
                (None, 'absent'), ('', 'absent'), ('sip:', 'absent'), ('<>', 'absent'), (';transport=tls', 'absent')):
            with self.subTest(value=value):
                self.assertEqual(sip_user_seen(value, seat), said)

    def test_the_one_time_value_is_matched_absent_or_another(self):
        nonce_hash = digest('n' * 43)
        for given, said in (('n' * 43, 'matched'), ('f' * 43, 'other'), ('short', 'other'), (7, 'other'),
                            (None, 'absent'), ('', 'absent')):
            self.assertEqual(nonce_seen({'dest': given}, nonce_hash), said)
        self.assertEqual(nonce_seen({}, nonce_hash), 'absent')
        self.assertEqual(nonce_seen('not a table', nonce_hash), 'absent')

    def test_what_a_read_says_of_the_leg_is_words_only(self):
        sid, raw = self.sip_read()
        self.assertEqual(leg_seen(raw, sid, self.SEAT),
                         {'call': 'matched', 'nonce_field': 'present', 'endpoint': 'matched'})
        sid, raw = self.sip_read(dest=None, cid_num='someone.else@sip.invalid')
        self.assertEqual(leg_seen(raw, sid, self.SEAT),
                         {'call': 'matched', 'nonce_field': 'absent', 'endpoint': 'other'})
        sid, raw = self.sip_read(call_uuid='22222222-2222-4222-8222-222222222222', cid_num=None)
        self.assertEqual(leg_seen(raw, sid, self.SEAT),
                         {'call': 'other', 'nonce_field': 'present', 'endpoint': 'absent'})
        for seen in (leg_seen(raw, sid, self.SEAT), leg_seen(['x'], sid, self.SEAT)):
            self.assertLessEqual(set(seen.values()), {'matched', 'other', 'present', 'absent'})

    def test_an_incoming_step_rings_sip_phones_and_numbers_in_one_dial(self):
        work = fromstring(inbound_step('+12025550199', 20, 60, seats=[self.SEAT, 'other@sip.invalid'],
                                       numbers=['+13125550144'])).find('work')
        dial = work.find('dial')
        self.assertEqual([(child.tag, child.text) for child in dial],
                         [('sipaccount', self.SEAT), ('sipaccount', 'other@sip.invalid'), ('number', '13125550144')])
        self.assertEqual(dial.attrib, {'timeout': '20', 'max-call-duration': '60', 'caller-id-number': '12025550199'})
        self.assertEqual([child.tag for child in work], ['dial', 'hangup'])
        self.assertEqual([child.tag for child in fromstring(inbound_step(
            '+12025550199', 20, 60, seats=[self.SEAT], last=False)).find('work')], ['dial'])
        for bad in ('seat5073', 'sip:seat5073@host', 'a b@host', 'seat@host;x=y', '</sipaccount><dial>', None):
            with self.assertRaises(ProviderError):
                inbound_step('+12025550199', 20, 60, seats=[bad])
            with self.assertRaises(ProviderError):
                sip_address(bad)
        self.assertEqual(sip_address(self.SEAT), self.SEAT)

    def test_a_leading_plus_on_carrier_numbers_is_accepted_once(self):
        self.assertEqual(carrier_digits('+12025555073'), '12025555073')
        self.assertEqual(carrier_digits('12025555073'), '12025555073')
        for bad in ('++12025555073', '+1202-555', '', '+', None, 5):
            self.assertIsNone(carrier_digits(bad))
        sid = str(uuid4())
        live = {carrier.CALL_UUID: sid, carrier.STATUS: carrier.INBOUND_LIVE}
        for called in ('+12025555073', '12025555073'):
            raw = dict(live, **{carrier.INBOUND_CALLED: called})
            self.assertTrue(verified_inbound(raw, sid, '+12025555073'))
            self.assertFalse(verified_inbound(raw, sid, '+12025555074'))
        for caller in ('+13125550111', '13125550111'):
            self.assertEqual(inbound_caller({carrier.INBOUND_CALLER: caller}), '+13125550111')
        for caller in ('++13125550111', '+0125550111', 'x'):
            self.assertEqual(inbound_caller({carrier.INBOUND_CALLER: caller}), '')

    def test_a_child_leg_that_is_not_named_is_never_believed(self):
        self.assertIsNone(carrier.CHILD_UUID)
        self.assertIsNone(carrier.CHILD_PARENT)
        self.assertEqual(child_ids([], 'parent'), [])
        with self.assertRaises(ProviderError):
            child_ids([{'uuid': str(uuid4()), 'parent_uuid': 'parent'}], 'parent')

    def test_every_non_success_answer_is_named_and_carries_its_status(self):
        sid = str(uuid4())
        for status, code in ((401, 'unauthorized'), (403, 'unauthorized'), (404, 'absent'), (400, 'http_error'),
                             (500, 'http_error'), (503, 'http_error')):
            with self.subTest(status=status), self.send(status, b''):
                with self.assertRaises(ProviderError) as caught:
                    self.client.call(sid)
            self.assertEqual((caught.exception.code, caught.exception.status), (code, status))
        for error in (requests.ConnectionError('https://x/?api_secret=secret-fixture'), requests.ConnectTimeout('x'),
                      requests.ReadTimeout('x')):
            with self.subTest(error=type(error).__name__), self.send(error=error):
                with self.assertRaises(ProviderError) as caught:
                    self.client.validates()
            self.assertEqual((caught.exception.code, caught.exception.status), ('unreachable', None))
            self.assertNotIn('secret-fixture', str(caught.exception))
        for body in (b'<html>', b'x' * (MAX_BYTES + 1)):
            with self.send(200, body):
                with self.assertRaises(ProviderError) as caught:
                    self.client.numbers()
            self.assertEqual((caught.exception.code, caught.exception.status), ('unknown', None))
        with self.send(404):
            with self.assertRaises(ProviderError) as caught:
                self.client.originate('a@example.invalid', '+12025550101', 'n' * 43, 'US-EAST')
        self.assertEqual(caught.exception.code, 'http_error')

    def test_the_carriers_own_connection_test_and_the_in_call_verbs_are_gone(self):
        for name in ('script_test', 'transfer', 'play', 'stop_audio'):
            self.assertFalse(hasattr(Client, name), name)

    def test_unresolved_credentials_are_never_provider_tokens(self):
        self.assertEqual(credential('synthetic-secret'), 'synthetic-secret')
        for value in (False, None, '', ' ', 'vault://x', 'encrypted://x', 'base64://x', 'x\n'):
            with self.assertRaises(ValueError):
                credential(value)
        self.assertEqual(parameter_key('c', 'secret'), 'connect.apidaze.c.secret')
        with self.assertRaises(ValueError):
            parameter_key('c', 'api_secret')

    def test_the_script_route_is_redacted_from_a_log_line_and_the_plan_id_stays(self):
        bearer, sid = 'b' * 43, str(uuid4())
        line = '127.0.0.1 - - "GET /connect_apidaze/xml/7/%s?session_id=%s&destination_number=%s&caller_id_number=12025550142 HTTP/1.1" 200 -' % (
            bearer, sid, 'n' * 43)
        shown = redact(line)
        for private in (bearer, sid, 'n' * 43, '12025550142'):
            self.assertNotIn(private, shown)
        self.assertIn('"GET /connect_apidaze/xml/7/<redacted> HTTP/1.1" 200 -', shown)
        self.assertEqual(redact(shown), shown)
        self.assertEqual(redact('GET /web/login'), 'GET /web/login')
        self.assertIn('xml/<redacted>/<redacted>', redact('GET /connect_apidaze/xml/%s' % bearer))

    def test_logs_redact_formatted_args_and_exception(self):
        for msg, args in [('GET %s', ('/connect_apidaze/xml/1/bearer',)),
                          ('GET https://host/?api_secret=SECRET', ())]:
            record = logging.LogRecord('werkzeug', 20, '', 1, msg, args, (Exception, Exception('SECRET'), None))
            Redact().filter(record)
            result = logging.Formatter().format(record)
            self.assertNotIn('SECRET', result)
            self.assertNotIn('bearer', result)
            self.assertIsNone(record.exc_info)

    def test_the_panels_words_equal_the_words_file(self):
        mirror = (ROOT / 'static/src/transports/apidaze_words.js').read_text()
        shown = dict(re.findall(r'^    ([A-Z_]+): "(.*)",$', mirror, re.MULTILINE))
        self.assertGreaterEqual(len(shown), 8)
        for name in ('ANSWERS_ONLY_DIAL', 'MIC_DENIED', 'SOCKET_BLOCKED'):
            self.assertIn(name, shown)
        for name, text in shown.items():
            with self.subTest(name=name):
                self.assertEqual(text, getattr(words, name))


if __name__ == '__main__':
    unittest.main()
