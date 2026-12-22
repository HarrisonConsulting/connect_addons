"""Recording against the fake carrier. A browser is given a local id and a local path. An address from the
carrier is dropped. The company flag is the one switch."""
import inspect
import json
from unittest.mock import patch

from odoo.addons.connect.models.channel import SOFTPHONE_RECORDING_OFF
from odoo.exceptions import UserError
from odoo.tests import new_test_user, tagged

from ..controllers.callback import Callback
from ..tools.client import Client
from .call_case import CallCase

LEAKS = (
    'cpaas-api.voipinnovations.com', 'voipinnovations', 'synthetic-secret',
    'api_secret', 'api_key', 'https://', 'http://',
)
VERBS = {
    'originate', 'call', 'children', 'hangup', 'validates', 'numbers',
    'external_scripts', 'update_external_script',
    'start_recording', 'stop_recording', 'recordings', 'recording_audio',
}
CLOSED = ('buy', 'purchase', 'release', 'provision', 'order')


class RecordingCase(CallCase):
    def setUp(self):
        super().setUp()
        self.env['ir.config_parameter'].sudo().set_param('connect.api_url', 'https://connect.invalid')
        self.channels = self.env['connect.channel'].with_user(self.user)

    def connected(self, mode='children_one'):
        carrier = self.dialing(mode)
        self.own = self.intent().sid
        return carrier

    def payload(self, **extra):
        return dict({'provider': 'apidaze', 'channel_sid': self.key, 'line_key': self.config._line_key()}, **extra)

    def refused(self, press, *args):
        """The words of a refusal. Not assertRaises: its savepoint would undo what was committed before it."""
        try:
            press(*args)
        except UserError as exc:
            return str(exc)
        self.fail('It was not refused.')

    @staticmethod
    def started(carrier):
        return [request for request in carrier.sent('POST') if request.path.endswith('/recording')]


@tagged('post_install', '-at_install')
class TestRecording(RecordingCase):
    def assert_private(self, payload):
        text = payload.decode() if isinstance(payload, bytes) else (
            payload if isinstance(payload, str) else json.dumps(payload))
        for needle in LEAKS:
            self.assertNotIn(needle, text, needle)

    def flag(self, on):
        self.env.company.sudo().connect_panel_recording = on

    def test_the_stored_recording_label_is_not_the_call_recording_label(self):
        call = self.env['connect.call']
        stored = call._fields['apidaze_recording_id']
        self.assertEqual(stored.string, 'Stored recording')
        self.assertNotEqual(stored.string, call._fields['recording'].string)

    def test_the_api_key_label_is_not_another_settings_label(self):
        fields_ = self.env['res.config.settings']._fields
        label = fields_['apidaze_api_key_input'].string
        self.assertEqual(label, 'APIdaze API key')
        for name, field in fields_.items():
            if name != 'apidaze_api_key_input':
                self.assertNotEqual(field.string, label, name)

    def test_flag_off_refuses(self):
        self.assertFalse(self.env.company.connect_panel_recording)
        carrier = self.connected()
        before = list(carrier.requests)
        offered = self.env['connect.channel'].softphone_capabilities('apidaze')
        self.assertFalse(offered['recording_start'])
        self.assertFalse(offered['recording_stop'])
        self.assertEqual(
            self.refused(self.channels.start_softphone_recording, self.payload()), SOFTPHONE_RECORDING_OFF)
        state = self.channels.get_softphone_recording_state(self.payload())
        self.assertEqual(state['error'], SOFTPHONE_RECORDING_OFF)
        self.assert_private(state)
        self.assertEqual(carrier.requests, before)

    def test_flag_on_calls_the_carrier_and_the_browser_sees_no_address(self):
        self.flag(True)
        carrier = self.connected()
        offered = self.env['connect.channel'].softphone_capabilities('apidaze')
        self.assertTrue(offered['recording_start'])
        self.assertTrue(offered['recording_stop'])
        self.assertFalse(offered['recording_pause'])
        self.assertFalse(offered['recording_resume'])
        payload = self.channels.start_softphone_recording(self.payload())
        self.assertEqual(payload['state'], 'on')
        self.assertTrue(payload['recording_path'].startswith('/connect_apidaze/recording/'))
        self.assertNotIn('?', payload['recording_path'])
        self.assert_private(payload)
        self.assertTrue(self.started(carrier))
        self.assertTrue(carrier.answers)
        self.assertIn('api_secret', json.dumps(carrier.answers))
        self.assertIn('cpaas-api.voipinnovations.com', json.dumps(carrier.answers))
        state = self.channels.get_softphone_recording_state(self.payload())
        self.assertEqual(state['recording_ref'], payload['recording_ref'])
        self.assert_private(state)
        stopped = self.channels.stop_softphone_recording(self.payload())
        self.assertEqual(stopped['state'], 'stopped')
        self.assert_private(stopped)
        self.assertTrue(any(
            request.method == 'DELETE' and request.path.endswith('/recording') for request in carrier.requests))
        row = self.env['connect.apidaze.recording'].browse(int(payload['recording_ref']))
        self.assertTrue(row.stopped)
        self.assertNotIn('http', row.carrier_ref)
        before = len(carrier.requests)
        status, body, headers = row._browser_response(self.user)
        self.assertEqual(status, 200)
        self.assertEqual(body, b'RIFF-local-audio')
        self.assert_private(body)
        self.assert_private(payload['recording_path'])
        names = [name.lower() for name, _value in headers]
        self.assertNotIn('location', names)
        self.assertEqual(headers[0], ('Content-Type', 'audio/wav'))
        self.assertGreater(len(carrier.requests), before)
        stranger = new_test_user(self.env, login='recording_stranger', groups='base.group_user,connect.group_user')
        before = len(carrier.requests)
        status, body, headers = row._browser_response(stranger)
        self.assertEqual((status, body), (404, b''))
        self.assertNotIn('location', [name.lower() for name, _value in headers])
        self.assertEqual(len(carrier.requests), before)
        source = inspect.getsource(Callback.recording)
        self.assertIn('_browser_response', source)
        self.assertNotIn('redirect', source.lower())
        self.assertNotIn('cpaas-api', source)
        self.assertNotIn('Location', source)

    def test_pause_and_resume_are_absent(self):
        channels = self.env['connect.channel']
        self.assertFalse(hasattr(channels, '_softphone_recording_pause_apidaze'))
        self.assertFalse(hasattr(channels, '_softphone_recording_resume_apidaze'))
        self.flag(True)
        offered = channels.softphone_capabilities('apidaze')
        self.assertFalse(offered['recording_pause'])
        self.assertFalse(offered['recording_resume'])
        self.assertTrue(hasattr(channels, '_softphone_recording_start_apidaze'))
        self.assertTrue(hasattr(channels, '_softphone_recording_stop_apidaze'))

    def test_the_client_can_ask_for_a_recording_and_still_cannot_change_a_number(self):
        verbs = {name for name, _member in inspect.getmembers(Client, inspect.isfunction)
                 if not name.startswith('_')}
        self.assertEqual(verbs, VERBS)
        source = inspect.getsource(Client)
        for word in CLOSED:
            self.assertNotIn(word, source.lower())
        client = Client('synthetic-app', 'synthetic-secret')
        sid = '00000000-0000-4000-8000-0000000000aa'
        with patch.object(Client, '_request', return_value={'recording_id': 'rec1'}) as request:
            client.start_recording(sid)
            client.stop_recording(sid)
            client.recordings(sid)
        self.assertEqual(
            [call.args[:2] for call in request.call_args_list],
            [('POST', 'calls/%s/recording' % sid), ('DELETE', 'calls/%s/recording' % sid),
             ('GET', 'calls/%s/recordings' % sid)])
        with patch.object(Client, '_audio', return_value=b'RIFF-local-audio') as audio:
            self.assertEqual(client.recording_audio(sid, 'rec1'), b'RIFF-local-audio')
        self.assertEqual(audio.call_args.args[:2], ('GET', 'calls/%s/recordings/rec1' % sid))
