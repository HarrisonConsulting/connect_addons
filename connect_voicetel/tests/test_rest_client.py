# -*- coding: utf-8 -*-
"""The VoiceTel numbers and messaging REST client. Fake HTTP only: no request leaves the test."""
import json
import logging
from unittest.mock import patch

import requests

from odoo.tests import BaseCase, tagged
from odoo.tools import file_open

from ..rest_client import RestClient, VoiceTelRestError

KEY = 'rest-key-0123456789'


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body
        self.content = b'' if body is None else json.dumps(body).encode()
        self.text = '' if body is None else json.dumps(body)

    def json(self):
        return self._body


class FakeVoiceTel:
    """Stands in for requests.Session.request and records what would have been sent."""

    def __init__(self):
        self.queue = []
        self.calls = []

    def reply(self, status, body=None):
        self.queue.append(FakeResponse(status, body))
        return self

    def fail(self, exception):
        self.queue.append(exception)
        return self

    def __call__(self, method, url, **kwargs):
        self.calls.append(dict(kwargs, method=method, url=url))
        if not self.queue:
            raise AssertionError('Unexpected request: {} {}'.format(method, url))
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def patch(self):
        return patch.object(requests.Session, 'request', self)

    def assert_drained(self, test):
        test.assertFalse(self.queue, 'a canned answer was never requested')


class CapturedLogs(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))
        if record.exc_info:
            self.lines.append(repr(record.exc_info[1]))


@tagged('post_install', '-at_install')
class TestVoiceTelRestClient(BaseCase):

    def setUp(self):
        super().setUp()
        self.fake = FakeVoiceTel()
        self.client = RestClient('api.voicetel.com', KEY)

    def test_every_request_carries_the_bearer_header_and_never_logs_the_key(self):
        logs = CapturedLogs()
        root = logging.getLogger()
        previous = root.level
        root.addHandler(logs)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, logs)
        self.addCleanup(root.setLevel, previous)
        self.fake.reply(200, {'status': 'success', 'data': {}}).reply(
            401, {'status': 'error', 'error': {'code': 401, 'message': 'Invalid token'}}
        ).fail(requests.ConnectionError('socket closed'))
        with self.fake.patch():
            self.client.request('GET', '/v2.2/inventory', params={'tnMask': '312'})
            with self.assertRaises(VoiceTelRestError):
                self.client.request('GET', '/v2.2/inventory')
            with self.assertRaises(VoiceTelRestError) as raised:
                self.client.request('GET', '/v2.2/inventory')
        for call in self.fake.calls:
            self.assertEqual(call['headers']['Authorization'], 'Bearer ' + KEY)
            self.assertEqual(call['headers']['Accept'], 'application/json')
            self.assertNotIn(KEY, call['url'])
        self.assertTrue(logs.lines, 'the client logged nothing at all, so the check proves nothing')
        self.assertFalse([line for line in logs.lines if KEY in line])
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)
        self.assertNotIn(KEY, str(raised.exception))

    def test_the_session_ignores_the_environment_and_refuses_redirects(self):
        self.fake.reply(200, {'status': 'success', 'data': {}})
        with self.fake.patch():
            self.client.request('GET', '/v2.2/inventory')
        call = self.fake.calls[0]
        self.assertEqual(call['timeout'], (5, 20))
        self.assertFalse(call['allow_redirects'])
        self.assertEqual(call['url'], 'https://api.voicetel.com/v2.2/inventory')
        self.assertFalse(self.client._session().trust_env)

    def test_a_redirect_is_an_error(self):
        self.fake.reply(302, None)
        with self.fake.patch(), self.assertRaises(VoiceTelRestError) as raised:
            self.client.request('GET', '/v2.2/inventory')
        self.assertEqual(raised.exception.code, 'redirect')
        self.assertFalse(raised.exception.nothing_changed)

    def test_success_bodies(self):
        self.fake.reply(201, {'status': 'success', 'data': {'orderId': '7'}}).reply(
            200, {'brandId': 'B1', 'status': 'ACTIVE'}).reply(204, None)
        with self.fake.patch():
            self.assertEqual(self.client.request('POST', '/v2.2/orders'), (201, {'orderId': '7'}))
            self.assertEqual(self.client.request('POST', '/v2/csp/brand/nonBlocking'),
                             (200, {'brandId': 'B1', 'status': 'ACTIVE'}))
            self.assertEqual(self.client.request('POST', '/v2.2/numbers/3125550100/release'), (204, None))

    def test_nothing_changed_follows_the_status(self):
        envelope = {'status': 'error', 'error': {'code': 400, 'message': 'Field Required: number'}}
        expected = {400: True, 401: True, 402: True, 403: True, 404: False, 409: False, 500: False}
        for status, nothing_changed in expected.items():
            self.fake.reply(status, envelope)
            with self.fake.patch(), self.assertRaises(VoiceTelRestError) as raised:
                self.client.request('POST', '/v2.2/orders')
            self.assertEqual(raised.exception.nothing_changed, nothing_changed, status)
            self.assertEqual(raised.exception.http_status, status)
        self.assertEqual(raised.exception.code, '400')
        self.assertEqual(raised.exception.message, 'Field Required: number')

    def test_a_502_on_orders_changed_nothing_and_elsewhere_is_unknown(self):
        self.fake.reply(502, {'status': 'error', 'error': {'code': 502, 'message': 'network refused'}})
        with self.fake.patch(), self.assertRaises(VoiceTelRestError) as raised:
            self.client.request('POST', '/v2.2/orders', safe_502=True)
        self.assertTrue(raised.exception.nothing_changed)
        self.fake.reply(502, {'status': 'error', 'error': {'code': 502, 'message': 'bad gateway'}})
        with self.fake.patch(), self.assertRaises(VoiceTelRestError) as raised:
            self.client.request('POST', '/v2.2/numbers/3125550100/release')
        self.assertFalse(raised.exception.nothing_changed)

    def test_the_registry_error_list_is_read(self):
        self.fake.reply(400, [{'code': 501, 'description': 'Invalid parameter', 'fields': ['brandId']}])
        with self.fake.patch(), self.assertRaises(VoiceTelRestError) as raised:
            self.client.request('POST', '/v2/csp/campaignBuilder')
        self.assertEqual((raised.exception.code, raised.exception.message),
                         ('501', 'Invalid parameter'))
        self.assertTrue(raised.exception.nothing_changed)

    def test_no_answer_leaves_the_outcome_unknown(self):
        self.fake.fail(requests.Timeout('read timed out'))
        with self.fake.patch(), self.assertRaises(VoiceTelRestError) as raised:
            self.client.request('POST', '/v2.2/orders', safe_502=True)
        self.assertEqual(raised.exception.code, 'network')
        self.assertFalse(raised.exception.nothing_changed)
        self.assertTrue(raised.exception.outcome_unknown)
        self.assertIsNone(raised.exception.__context__)

    def test_the_outcome_is_unknown_for_a_redirect_and_a_5xx_but_not_for_a_refusal(self):
        envelope = {'status': 'error', 'error': {'code': 500, 'message': 'boom'}}
        expected = {302: True, 500: True, 503: True, 400: False, 404: False, 409: False}
        for status, unknown in expected.items():
            self.fake.reply(status, envelope)
            with self.fake.patch(), self.assertRaises(VoiceTelRestError) as raised:
                self.client.request('POST', '/v2.2/orders')
            self.assertEqual(raised.exception.outcome_unknown, unknown, status)
        self.fake.reply(502, envelope)
        with self.fake.patch(), self.assertRaises(VoiceTelRestError) as raised:
            self.client.request('POST', '/v2.2/orders', safe_502=True)
        self.assertFalse(raised.exception.outcome_unknown)

    def test_the_host_guard_refuses_a_host_outside_voicetel(self):
        for host in ('evil.example.com', 'voicetel.com.evil.example', '', 'user:pw@api.voicetel.com'):
            with self.assertRaises(VoiceTelRestError) as raised:
                RestClient(host, KEY)
            self.assertEqual(raised.exception.code, 'host', host)
        self.assertEqual(RestClient('API.VoiceTel.com/', KEY).host, 'api.voicetel.com')
        self.assertEqual(RestClient('evil.example.com', KEY, allow_custom_host=True).host,
                         'evil.example.com')

    def test_no_key_is_refused_before_any_request(self):
        with self.assertRaises(VoiceTelRestError) as raised:
            RestClient('api.voicetel.com', '')
        self.assertEqual(raised.exception.code, 'no_key')
        self.assertEqual(self.fake.calls, [])

    def test_neutralization_blanks_the_key(self):
        with file_open('connect_voicetel/data/neutralize.sql') as handle:
            sql = handle.read()
        self.assertIn("'connect_voicetel.rest_api_key'", sql)
