"""Leaving a message, against the fake carrier. The call points at a local path."""
from xml.etree.ElementTree import fromstring

from odoo.tests import tagged

from ..tools.route import Stage, next_stage
from .fixtures import OTHER_CONFIG_NUMBER, script_fetch
from .test_inbound import InboundCase

LEAKS = ('http', 'https', 'synthetic', 'api_secret', 'cpaas-api', 'voipinnovations')


@tagged('post_install', '-at_install')
class TestVoicemail(InboundCase):
    def message_step(self):
        flow = self.env['connect.apidaze.callflow'].create({'name': 'Messages', 'config_id': self.config.id})
        self.env['connect.apidaze.callflow.step'].create({'callflow_id': flow.id, 'kind': 'voicemail'})
        self.number.callflow_id = flow
        return flow

    def assert_private_script(self, script):
        for needle in LEAKS:
            self.assertNotIn(needle, script, needle)

    def assert_rings(self, script):
        self.assertIn('<dial ', script)
        self.assertNotIn('<record', script)
        self.assert_private_script(script)

    def assert_message(self, script, sid):
        work = fromstring(script).find('work')
        self.assertEqual([child.tag for child in work], ['answer', 'speak', 'record', 'hangup'])
        record = work.find('record')
        self.assertEqual(set(record.attrib), {'timeout', 'finishonkey', 'playbeep'})
        self.assertNotIn('<dial', script)
        self.assert_private_script(script)
        row = self.row(sid)
        self.assertTrue(row.voicemail)
        self.assertFalse(self.notes)
        call = self.env['connect.call'].search([('apidaze_inbound_id', '=', row.id)])
        self.assertEqual(len(call), 1)
        recording = call.apidaze_recording_id
        self.assertEqual(recording.kind, 'voicemail')
        self.assertEqual(recording.call_id, call)
        self.assertEqual(recording.inbound_id, row)
        self.assertEqual(call.voicemail_url, recording._browser_path())
        self.assertTrue(call.voicemail_url.startswith('/connect_apidaze/recording/'))
        self.assertNotIn('http', call.voicemail_url)
        self.assertFalse(recording.carrier_ref)

    def test_a_number_that_takes_a_message_takes_it_and_links_the_call(self):
        self.number.voicemail = True
        carrier = self.carrier()
        sid, script = self.incoming(carrier)
        self.assertEqual(self.number._inbound_route(), [-1])
        self.assert_message(script, sid)

    def test_a_voicemail_first_step_parks_then_records(self):
        self.number.voicemail = True
        carrier = self.carrier()
        sid = carrier.receive(OTHER_CONFIG_NUMBER)
        carrier.wait_for_script(sid)
        params = script_fetch(sid, OTHER_CONFIG_NUMBER)
        script = self.fetch(params)
        self.assertTrue(self.held(script))
        self.assertNotIn('<record', script)
        self.assertFalse(self.row(sid).voicemail)
        self.assertFalse(carrier.requests)
        carrier.hold(sid)
        self.assert_message(self.fetch(params), sid)
        self.assertEqual([request.path for request in carrier.requests], ['calls/' + sid])

    def test_a_number_without_the_message_flag_rings(self):
        carrier = self.carrier()
        sid, script = self.incoming(carrier)
        self.assert_rings(script)
        self.assertFalse(self.row(sid).voicemail)
        self.assertEqual(self.number._inbound_route(), [0])

    def test_a_callflow_takes_a_message_and_links_the_call(self):
        self.message_step()
        carrier = self.carrier()
        sid, script = self.incoming(carrier)
        self.assert_message(script, sid)
        self.assertEqual([request.method for request in carrier.requests], ['GET'])

    def test_a_message_step_with_no_phones_is_still_the_next_step(self):
        self.assertEqual(next_stage([Stage(), Stage(voicemail=True)]), 1)
        self.assertIsNone(next_stage([Stage()]))
        self.assertIsNone(next_stage([Stage(voicemail=False)], 0))
