# -*- coding: utf-8 -*-
"""Twilio's callbacks and background jobs meet on one recording and one call leg."""
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from psycopg2.errors import SerializationFailure

from odoo import fields
from odoo.service.model import retrying
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.connect.tests.common_race import WAV, RaceCase
from odoo.addons.connect.tools.job import job_transaction

ACCOUNT = 'AC' + 'a' * 32


@tagged('post_install', '-at_install')
class TestTwilioJobRace(RaceCase):

    PARAMS = {'account_sid': ACCOUNT, 'twilio_region': 'us1', 'fetch_call_prices': True,
              'twilio_batch_mode': False, 'twilio_require_redaction': False}

    def setUp(self):
        super().setUp()
        self.leg = 'CA' + uuid4().hex
        self.audio = 'RE' + uuid4().hex

    def our_sids(self):
        return [self.leg, self.tag]

    def _recording(self, **values):
        return self.committed_recording(
            channel={'sid': self.leg, 'twilio_account_sid': ACCOUNT}, **dict({
                'sid': self.audio, 'call_sid': self.leg, 'twilio_account_sid': ACCOUNT,
                'twilio_audio_state': 'available', 'status': 'processing',
                'media_url': 'https://api.twilio.com/%s' % self.audio}, **values))

    def _recording_status(self, env, voicemail=False):
        row = SimpleNamespace(
            account_sid=ACCOUNT, sid=self.audio, call_sid=self.leg, conference_sid=None, status='completed',
            source='RecordVerb' if voicemail else 'DialVerb', error_code=None, duration='23', start_time=None, price=None, price_unit=None,
            channels=2, encryption_details=None, media_url='https://api.twilio.com/%s' % self.audio)
        with patch.object(type(env['connect.recording']), '_twilio_fetch_audio', return_value=row):
            handler = env['connect.call'].on_vm_recording_status if voicemail else \
                env['connect.recording'].on_recording_status
            self.assertTrue(handler({
                'AccountSid': ACCOUNT, 'RecordingSid': self.audio, 'CallSid': self.leg,
                'RecordingStatus': 'completed'}))

    def _call_status(self, env):
        env['connect.call'].on_call_status({
            'AccountSid': ACCOUNT, 'CallSid': self.leg, 'Caller': '+15550100', 'Called': '+15550101',
            'To': '+15550101', 'Direction': 'inbound', 'CallStatus': 'completed', 'CallDuration': '23'})

    def test_the_transcript_outlives_the_recording_callback(self):
        recording_id = self._recording()
        self.during = [self._recording_status]
        self.transcribe(recording_id)
        self.assert_transcribed(recording_id)
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertEqual((recording.status, recording.duration), ('completed', 23))

    def test_one_transaction_loses_the_transcript(self):
        recording_id = self._recording()
        self.during = [self._recording_status]
        with self.assertRaises(SerializationFailure):
            self.transcribe_in_one_transaction(recording_id)

    def test_the_transcript_outlives_the_call_status_callback(self):
        recording_id = self._recording()
        self.during = [self._call_status]
        self.transcribe(recording_id)
        self.assert_transcribed(recording_id)
        with self.committed() as env:
            self.assertEqual(env['connect.recording'].browse(recording_id).call.status, 'completed')

    def test_a_voicemail_reported_twice_at_the_same_moment_is_shown(self):
        with self.committed() as env:
            call = env['connect.call'].create(self.call_values())
            env['connect.channel'].create({
                'call': call.id, 'sid': self.leg, 'status': 'in-progress', 'technical_direction': 'inbound',
                'twilio_account_sid': ACCOUNT})
            call_id = call.id
        Recording = type(self.env['connect.recording'])
        prepare = Recording.prepare_data
        meanwhile = []

        def prepare_data(recording, row, **options):
            values = prepare(recording, row, **options)
            if not meanwhile:
                meanwhile.append(True)
                with self.committed() as other:
                    other['connect.recording'].create(
                        dict(prepare(other['connect.recording'], row), sid=self.audio))
            return values

        with self.committed() as env, patch.object(Recording, 'prepare_data', prepare_data), \
                mute_logger('odoo.sql_db', 'odoo.service.model'), \
                patch('odoo.service.model.time.sleep'), \
                patch.object(type(env['connect.call']), '_store_voicemail_as_attachment'):
            retrying(lambda: self._recording_status(env, voicemail=True), env)
        self.assertTrue(meanwhile)
        with self.committed() as env:
            recording = env['connect.recording'].search([('sid', '=', self.audio)])
            self.assertEqual(len(recording), 1)
            self.assertTrue(recording.twilio_voicemail)
            self.assertEqual(env['connect.call'].browse(call_id).voicemail_url, recording.media_url)

    def _needs_voicemail_text(self):
        """Twilio leaves a voicemail out of call transcription; the add-on with this job writes its text."""
        if not hasattr(type(self.env['connect.call']), '_transcribe_voicemail_job'):
            self.skipTest('no installed add-on writes the text of a voicemail')

    def test_a_voicemail_is_sent_once_when_a_call_status_arrives_during_the_work(self):
        self._needs_voicemail_text()
        with self.committed() as env:
            call = env['connect.call'].create(self.call_values())
            env['connect.channel'].create({
                'call': call.id, 'sid': self.leg, 'status': 'in-progress', 'technical_direction': 'inbound',
                'twilio_account_sid': ACCOUNT})
            call_id = call.id
        with patch.object(type(self.env['connect.call']), '_store_voicemail_as_attachment'):
            for _delivery in range(2):
                with self.committed() as env:
                    self._recording_status(env, voicemail=True)
        self.during = [self._call_status]
        with self.committed() as env:
            ours = env['connect.recording'].search([('call', '=', call_id)]).ids
        self.assertTrue(self.voicemail_text(call_id))
        with self.job() as env, self.only(ours):
            env['connect.recording']._cron_transcribe_recordings()
        self.assert_voicemail_sent_once(call_id)

    def test_a_repeated_voicemail_report_does_not_send_it_again(self):
        self._needs_voicemail_text()
        with self.committed() as env:
            call = env['connect.call'].create(self.call_values())
            env['connect.channel'].create({
                'call': call.id, 'sid': self.leg, 'status': 'in-progress', 'technical_direction': 'inbound',
                'twilio_account_sid': ACCOUNT})
            call_id = call.id

        def report(env):
            self._recording_status(env, voicemail=True)

        with patch.object(type(self.env['connect.call']), '_store_voicemail_as_attachment'):
            with self.committed() as env:
                report(env)
            self.assert_a_repeat_is_not_sent(call_id, report)
        self.assert_voicemail_sent_once(call_id)

    def test_audio_withheld_during_the_work_keeps_the_transcript_out(self):
        recording_id = self._recording()
        self.during = [lambda env: env['connect.recording'].browse(recording_id).write(
            {'twilio_audio_state': 'review'})]
        self.transcribe(recording_id)
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertFalse(recording.transcript)
            self.assertFalse(recording.transcription_pending)

    def test_audio_withheld_during_the_download_is_not_archived(self):
        recording_id = self._recording(recording_attachment=False)
        Recording = type(self.env['connect.recording'])

        def download(_recording):
            self.arrive()
            return WAV

        self.during = [lambda env: env['connect.recording'].browse(recording_id).write(
            {'twilio_audio_state': 'review'})]
        with self.job() as env, patch.object(Recording, '_archive_mode', return_value='attachment'), \
                patch.object(Recording, '_archive_available', return_value=False), \
                patch.object(Recording, '_download_recording_bytes', download), job_transaction(env):
            self.assertFalse(env['connect.recording'].browse(recording_id)._ingest_archive_copy())
        self.assertFalse(self.during)
        with self.committed() as env:
            self.assertFalse(env['connect.recording'].browse(recording_id).recording_attachment)

    def test_a_price_check_neither_blocks_nor_loses_to_a_call_status_callback(self):
        recording_id = self._recording()
        with self.committed() as env:
            leg = env['connect.recording'].browse(recording_id).channel
            leg.write({'status': 'completed', 'twilio_charge_state': 'pending',
                       'twilio_charge_due': fields.Datetime.now()})
            leg_id = leg.id

        def snapshot(_leg):
            self.arrive()
            return {'twilio_charge_state': 'priced', 'twilio_charge_amount': '-0.00750',
                    'twilio_charge_unit': 'USD'}

        self.during = [lambda env: env['connect.channel'].browse(leg_id).write({'duration': 23})]
        with self.job() as env, patch.object(
                type(env['connect.channel']), '_twilio_price_snapshot', snapshot):
            env['connect.call'].fetch_call_prices_batch()
        with self.committed() as env:
            leg = env['connect.channel'].browse(leg_id)
            self.assertEqual((leg.twilio_charge_state, leg.duration), ('priced', 23))
            self.assertEqual(leg.call.twilio_connectivity_cost, '0.00750 USD')


@tagged('post_install', '-at_install')
class TestTwilioJobRaceAlone(TestTwilioJobRace):

    ALONE = True
    allow_inherited_tests_method = True
