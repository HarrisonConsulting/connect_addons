# -*- coding: utf-8 -*-
"""HTTP-level tests for the signed VoiceTel webhooks.

The routes are auth='public', so the X-Twilio-Signature check is the only
gate. These requests go through the real controller, signed the way
VoiceML signs them.
"""
import json
from contextlib import nullcontext
from unittest.mock import patch

from voiceml.webhooks import compute_signature

from odoo.tests import HttpCase, tagged

from odoo.addons.connect_voicetel.controllers.voicetel_webhooks import signed_url

SECRET = 'test-api-key'
INVALID = 'Invalid VoiceTel request!'


@tagged('post_install', '-at_install')
class TestWebhookHttp(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Settings = cls.env['connect.settings']
        Settings.set_param('voicetel_api_key', SECRET)
        Settings.set_param('voicetel_verify_requests', True)
        Settings.set_param('voicetel_auto_sync', False)
        cls.callflow = cls.env['connect.voicetel.callflow'].create({
            'name': 'HTTP test flow',
            'prompt_message': 'Press one for sales',
            'gather_input': True,
        })

    def _post(self, path, params, secret=SECRET, sign=True, expected_log=None,
              log_channel='odoo.addons.connect_voicetel.controllers.voicetel_webhooks',
              log_level='ERROR'):
        url = signed_url(self.base_url() + path)
        headers = {}
        if sign:
            headers['X-Twilio-Signature'] = compute_signature(secret, url, params)
        capture = self.assertLogs(log_channel, level='WARNING') if expected_log else nullcontext()
        with capture as logged:
            response = self.url_open(path, data=params, headers=headers)
        if expected_log:
            self.assertEqual([(r.name, r.levelname, r.getMessage()) for r in logged.records],
                             [(log_channel, log_level, expected_log)])
        return response

    def _gather_path(self):
        return '/voicetel/webhook/callflow/%d/gather' % self.callflow.id

    def test_signed_gather_runs_as_webhook_user(self):
        response = self._post(self._gather_path(), {'CallSid': 'CA1', 'Digits': '9'},
            expected_log='Gather choice digits: 9, speech: None not found in Call Flow HTTP test flow',
            log_channel='odoo.addons.connect_voicetel.models.callflow', log_level='WARNING')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(INVALID, response.text)
        self.assertIn('We received wrong input', response.text)

    def test_unsigned_gather_is_refused(self):
        response = self._post(self._gather_path(), {'Digits': '9'}, sign=False, expected_log='VoiceTel request carries no signature.')
        self.assertIn(INVALID, response.text)
        self.assertNotIn('We received wrong input', response.text)

    def test_wrongly_signed_gather_is_refused(self):
        response = self._post(self._gather_path(), {'Digits': '9'}, secret='other-key', expected_log='VoiceTel request is not valid; is HTTPS set up?')
        self.assertIn(INVALID, response.text)

    def test_tampered_params_are_refused(self):
        url = signed_url(self.base_url() + self._gather_path())
        signature = compute_signature(SECRET, url, {'Digits': '1'})
        with self.assertLogs('odoo.addons.connect_voicetel.controllers.voicetel_webhooks', level='WARNING') as logged:
            response = self.url_open(
                self._gather_path(), data={'Digits': '9'},
                headers={'X-Twilio-Signature': signature})
        self.assertEqual([(r.name, r.levelname, r.getMessage()) for r in logged.records],
            [('odoo.addons.connect_voicetel.controllers.voicetel_webhooks', 'ERROR',
              'VoiceTel request is not valid; is HTTPS set up?')])
        self.assertIn(INVALID, response.text)

    def test_disabled_verification_rejects_signed_request(self):
        self.env['connect.settings'].set_param('voicetel_verify_requests', False)
        response = self._post(self._gather_path(), {'Digits': '9'},
            expected_log='SECURITY: VoiceTel webhook signature verification is disabled; rejecting the request.', log_level='CRITICAL')
        self.assertIn(INVALID, response.text)

    def test_empty_api_key_rejects_signed_request(self):
        self.env['connect.settings'].set_param('voicetel_api_key', False)
        response = self._post(self._gather_path(), {'Digits': '9'}, secret='',
            expected_log='SECURITY: VoiceTel webhook signature verification has no API key; rejecting the request.', log_level='CRITICAL')
        self.assertIn(INVALID, response.text)

    def test_signed_number_webhook_succeeds(self):
        params = {'CallSid': 'CA2', 'Called': '+15550000000', 'Caller': '+15551111111'}
        with patch.object(type(self.env['connect.call']), 'on_voicetel_call_status',
                          return_value=False):
            response = self._post('/voicetel/webhook/number', params)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(INVALID, response.text)
        self.assertIn('Number not found', response.text)

    def test_uuid_voice_fetch_and_ca_status_share_one_terminal_call(self):
        raw_sid = '4cf3d5c5-2573-4e44-ba2c-b2fdca1967c8'
        sid = 'CA4cf3d5c525734e44ba2cb2fdca1967c8'
        params = {'CallSid': raw_sid, 'Called': '+15550000000', 'Caller': '+15551111111',
                  'To': '+15550000000', 'Direction': 'inbound', 'CallStatus': 'ringing'}
        response = self._post('/voicetel/webhook/number', params)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(INVALID, response.text)
        channel = self.env['connect.channel'].search([('sid', 'in', [raw_sid, sid])])
        self.assertEqual(len(channel), 1)
        self.assertEqual(channel.sid, sid)
        call = channel.call
        self.assertTrue(call)
        complete = dict(params, CallSid=sid, CallStatus='completed', CallDuration='8')
        self.assertEqual(self._post('/voicetel/webhook/callstatus', complete).status_code, 200)
        # Replayed raw-ID ringing fetches and shorter terminal receipts preserve final state.
        self.assertEqual(self._post('/voicetel/webhook/number', params).status_code, 200)
        self.assertEqual(self._post('/voicetel/webhook/callstatus',
            dict(complete, CallDuration='0')).status_code, 200)
        self.env.invalidate_all()
        channels = self.env['connect.channel'].search([('sid', 'in', [raw_sid, sid])])
        self.assertEqual(channels.ids, channel.ids)
        self.assertEqual(channels.call, call)
        self.assertEqual((channels.status, channels.duration), ('completed', 8))
        self.assertEqual((call.status, call.duration), ('completed', 8))

    def test_raw_uuid_normalization_follows_signature_validation(self):
        params = {'CallSid': '4cf3d5c5-2573-4e44-ba2c-b2fdca1967c8'}
        with patch('odoo.addons.connect_voicetel.controllers.voicetel_webhooks.canonical_call_params') as normalize:
            response = self._post('/voicetel/webhook/callstatus', params, secret='wrong-key', expected_log='VoiceTel request is not valid; is HTTPS set up?')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.text, '')
            normalize.assert_not_called()

    def test_unsigned_number_webhook_is_refused(self):
        params = {'CallSid': 'CA2', 'Called': '+15550000000'}
        with patch.object(type(self.env['connect.call']), 'on_voicetel_call_status',
                          return_value=False) as handler:
            unsigned = self._post('/voicetel/webhook/number', params, sign=False, expected_log='VoiceTel request carries no signature.')
            wrong = self._post('/voicetel/webhook/number', params, secret='other-key', expected_log='VoiceTel request is not valid; is HTTPS set up?')
        self.assertIn(INVALID, unsigned.text)
        self.assertIn(INVALID, wrong.text)
        handler.assert_not_called()

    def test_unsigned_message_is_refused(self):
        with patch.object(type(self.env['connect.message']), 'voicetel_receive',
                          return_value='') as handler:
            response = self._post('/voicetel/webhook/message',
                                  {'MessageSid': 'SM1', 'Body': 'x'}, sign=False, expected_log='VoiceTel request carries no signature.')
        self.assertIn(INVALID, response.text)
        handler.assert_not_called()

    def test_unsigned_status_callbacks_answer_empty(self):
        for path, model, method in (
            ('/voicetel/webhook/recordingstatus', 'connect.recording',
             'on_voicetel_recording_status'),
            ('/voicetel/webhook/callstatus', 'connect.call', 'on_voicetel_call_status'),
        ):
            with self.subTest(path=path), patch.object(
                    type(self.env[model]), method, return_value=True) as handler:
                response = self._post(path, {'CallSid': 'CA3'}, sign=False, expected_log='VoiceTel request carries no signature.')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.text, '')
                handler.assert_not_called()

    def test_unsigned_call_action_is_refused(self):
        with patch.object(type(self.env['connect.call']), 'on_voicetel_call_action',
                          return_value='<Response/>') as handler:
            response = self._post('/voicetel/webhook/callaction', {'CallSid': 'CA4'},
                                  sign=False, expected_log='VoiceTel request carries no signature.')
        self.assertIn(INVALID, response.text)
        handler.assert_not_called()

    def test_gather_handler_is_not_public_rpc(self):
        admin = self.env.ref('base.user_admin')
        admin.password = 'Rpc-surface-pw-1'
        self.authenticate(admin.login, 'Rpc-surface-pw-1')
        with self.assertLogs('odoo.http', level='WARNING') as logged:
            response = self.url_open(
                '/web/dataset/call_kw/connect.voicetel.callflow/gather_action',
                data=json.dumps({'jsonrpc': '2.0', 'method': 'call', 'params': {
                    'model': 'connect.voicetel.callflow', 'method': 'gather_action',
                    'args': [self.callflow.id, {'Digits': '9'}], 'kwargs': {}}}),
                headers={'Content-Type': 'application/json'})
        self.assertEqual([(r.name, r.levelname, r.getMessage()) for r in logged.records],
            [('odoo.http', 'WARNING',
              "Private methods (such as 'connect.voicetel.callflow.gather_action') cannot be called remotely.")])
        body = response.json()
        self.assertIn('error', body)
        self.assertNotIn('result', body)
