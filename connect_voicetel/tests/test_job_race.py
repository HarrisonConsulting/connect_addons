# -*- coding: utf-8 -*-
"""VoiceML's callbacks and background jobs meet on one recording and one call."""
from unittest.mock import patch

from psycopg2.errors import SerializationFailure

from odoo.service.model import retrying
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.connect.tests.common_race import WAV, RaceCase


@tagged('post_install', '-at_install')
class TestVoiceTelJobRace(RaceCase):

    PARAMS = {'voicetel_fetch_call_prices': True}

    def _url(self):
        host = self.env['connect.settings']._voicetel_api_host()
        return 'https://%s/Recordings/%s' % (host, self.tag)

    def _recording(self, **values):
        return self.committed_recording(media_url=self._url(), **values)

    def _recording_status(self, env):
        env['connect.recording'].on_voicetel_recording_status({
            'RecordingSid': self.tag, 'CallSid': self.tag, 'RecordingDuration': '23',
            'RecordingStatus': 'completed', 'RecordingUrl': self._url(), 'RecordingSource': 'DialVerb'})

    def test_the_transcript_outlives_the_recording_callback(self):
        recording_id = self._recording()
        self.during = [self._recording_status]
        self.transcribe(recording_id)
        self.assert_transcribed(recording_id)
        with self.committed() as env:
            self.assertEqual(env['connect.recording'].browse(recording_id).duration, 23)

    def test_one_transaction_loses_the_transcript(self):
        recording_id = self._recording()
        self.during = [self._recording_status]
        with self.assertRaises(SerializationFailure):
            self.transcribe_in_one_transaction(recording_id)

    def test_a_recording_callback_that_loses_is_replayed_and_keeps_the_audio(self):
        recording_id = self._recording(recording_attachment=False)
        fetched = []

        def fetch(_recordings, _url):
            fetched.append(1)
            self.arrive()
            return WAV, 'audio/wav'

        self.during = [lambda env: env['connect.recording'].browse(recording_id).write({'summary': 'ours'})]
        with self.job() as env, mute_logger('odoo.sql_db', 'odoo.service.model'), patch.object(
                type(env['connect.recording']), '_voicetel_fetch_media', fetch):
            # The callback has read the recording and not written it when the job stores its result.
            with patch.object(type(env['connect.recording']), 'write', self._write_after_fetch(env)):
                retrying(lambda: self._recording_status(env), env)
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertTrue(recording.recording_attachment)
            self.assertEqual(recording.duration, 23)
            self.assertIn('ours', recording.summary)

    def _write_after_fetch(self, env):
        """The recording's write, leaving the callback's own values out until the download is done."""
        original = type(env['connect.recording']).write

        def write(records, vals):
            if records.env.cr is env.cr and self.during and 'recording_attachment' not in vals:
                return True
            return original(records, vals)
        return write

    def test_a_price_check_outlives_a_callback(self):
        recording_id = self._recording()
        with self.committed() as env:
            call = env['connect.recording'].browse(recording_id).call
            call.write({'status': 'completed', 'voicetel_call_sid': self.tag})
            call_id = call.id

        def price(_calls, call, _sid):
            if call.id == call_id:
                self.arrive()
                return {'voicetel_price': 0.02, 'voicetel_price_unit': 'USD', 'voicetel_is_price_fetched': True}
            return False

        self.during = [lambda env: env['connect.call'].browse(call_id).write({'duration': 23})]
        with self.job() as env, patch.object(
                type(env['connect.call']), '_voicetel_fetch_call_price', price):
            env['connect.call'].voicetel_fetch_call_prices_batch()
        with self.committed() as env:
            call = env['connect.call'].browse(call_id)
            self.assertTrue(call.voicetel_is_price_fetched)
            self.assertEqual((call.voicetel_price, call.duration), (0.02, 23))


@tagged('post_install', '-at_install')
class TestVoiceTelJobRaceAlone(TestVoiceTelJobRace):

    ALONE = True
    allow_inherited_tests_method = True
