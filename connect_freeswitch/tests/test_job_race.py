# -*- coding: utf-8 -*-
"""The call record and a background job meet on the recording FreeSWITCH uploaded."""
import base64
from unittest.mock import patch
from uuid import uuid4

from psycopg2.errors import SerializationFailure

from odoo.service.model import retrying
from odoo.tests import HttpCase, tagged
from odoo.tools import mute_logger

from odoo.addons.connect.tests.common_race import SAID, WAV, RaceCase

CDR = 'odoo.addons.connect_freeswitch.controllers.freeswitch_cdr'
SQL = 'odoo.sql_db'
REPLAY = 'odoo.service.model'


class Conflict(SerializationFailure):
    """The database's refusal of a write, with the code a live cursor gives it."""

    pgcode = '40001'


@tagged('post_install', '-at_install')
class TestCallRecordRace(RaceCase):

    def _cdr(self):
        return {'uuid': self.tag, 'caller': '+15550100', 'called': '+15550101', 'direction': 'inbound',
                'odoo_call_direction': 'inbound', 'hangup_cause': 'NORMAL_CLEARING', 'duration': 17}

    def _call_record(self, env):
        env['connect.call'].on_freeswitch_cdr(self._cdr())

    def _uploaded(self):
        """A recording whose call record has not come yet."""
        return self.committed_recording(linked=False, source='freeswitch')

    def _assert_linked(self, recording_id):
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertEqual(recording.channel.sid, self.tag)
            self.assertTrue(recording.call)
            self.assertEqual(recording.duration, 17)

    def test_the_transcript_outlives_the_call_record(self):
        recording_id = self._uploaded()
        self.during = [self._call_record]
        self.transcribe(recording_id)
        self._assert_linked(recording_id)
        self.assert_transcribed(recording_id)

    def test_one_transaction_loses_the_transcript(self):
        recording_id = self._uploaded()
        self.during = [self._call_record]
        with self.assertRaises(SerializationFailure):
            self.transcribe_in_one_transaction(recording_id)
        self._assert_linked(recording_id)

    def _replayed_after_a_conflict_in(self, model, method):
        """Process a call record whose step METHOD meets a concurrent write the first time."""
        recording_id = self._uploaded()
        Model = type(self.env[model])
        original = getattr(Model, method)
        runs = []

        def step(records, *args, **kwargs):
            runs.append(1)
            if len(runs) == 1:
                raise Conflict()
            return original(records, *args, **kwargs)

        with self.job() as env, patch.object(Model, method, step), mute_logger(SQL, REPLAY), \
                self.assertNoLogs('odoo.addons.connect.models.call', 'ERROR'):
            retrying(lambda: self._call_record(env), env)
        self.assertGreater(len(runs), 1)
        self._assert_linked(recording_id)

    def test_a_conflict_while_the_origin_is_assigned_is_replayed(self):
        self._replayed_after_a_conflict_in('connect.call', '_assign_originate_origin')

    def test_a_conflict_while_the_call_is_registered_is_replayed(self):
        self._replayed_after_a_conflict_in('connect.call', '_get_registration_records')

    def test_a_conflict_while_the_call_is_posted_is_replayed(self):
        Call = type(self.env['connect.call'])
        with patch.object(Call, '_get_registration_records', lambda call: call):
            self._replayed_after_a_conflict_in('connect.call', 'message_post')

    def test_a_call_record_that_loses_is_replayed_and_links_the_recording(self):
        recording_id = self._uploaded()
        tries = []
        Call = type(self.env['connect.call'])
        process = Call.process_call_event

        def job_stores_first(calls, *args, **kwargs):
            result = process(calls, *args, **kwargs)
            tries.append(1)
            self.arrive()
            return result

        self.during = [lambda env: env['connect.recording'].browse(recording_id).write({'summary': 'ours'})]
        with self.job() as env, patch.object(Call, 'process_call_event', job_stores_first), \
                mute_logger(SQL, REPLAY):
            retrying(lambda: self._call_record(env), env)
        self.assertEqual(len(tries), 2)
        self._assert_linked(recording_id)
        with self.committed() as env:
            self.assertIn('ours', env['connect.recording'].browse(recording_id).summary)


@tagged('post_install', '-at_install')
class TestCallRecordRaceAlone(TestCallRecordRace):

    ALONE = True
    allow_inherited_tests_method = True


@tagged('post_install', '-at_install')
class TestVoicemailsWritten(RaceCase):
    """Voicemails are written by the wake each one brings, with the sweep a day away."""

    PARAMS = {'transcript_calls': True, 'freeswitch_voicemail_announce': False}

    def setUp(self):
        super().setUp()
        self.recording_ids = []

    def our_sids(self):
        return ['%s-%d' % (self.tag, number) for number in range(5)]

    def _leave_voicemail(self, _env=None):
        """The upload and then the call record, each in its own request."""
        sid = self.our_sids()[len(self.recording_ids)]
        with self.committed() as env:
            self.recording_ids.append(env['connect.recording'].create({
                'sid': sid, 'call_sid': sid, 'status': 'completed', 'source': 'freeswitch_voicemail',
                'recording_attachment': base64.b64encode(WAV), 'recording_filename': sid + '.wav'}).id)
        with self.job() as env:
            self._call_record(env, sid)

    def _call_record(self, env, sid, duration=17):
        retrying(lambda: env['connect.call'].on_freeswitch_cdr({
            'uuid': sid, 'caller': '+15550100', 'called': '+15550101', 'direction': 'inbound',
            'odoo_call_direction': 'inbound', 'hangup_cause': 'NORMAL_CLEARING', 'duration': duration}), env)

    def _assert_written(self, count):
        self.assert_route()
        self.assertEqual(len(self.recording_ids), count)
        # The voicemail text is taken from the recording and not asked for again.
        with self.committed() as env:
            calls = env['connect.recording'].browse(self.recording_ids).call.ids
        for call_id in calls:
            self.assertTrue(self.voicemail_text(call_id))
        self.assertEqual(self.times_sent(), count)
        with self.committed() as env:
            for recording in env['connect.recording'].browse(self.recording_ids):
                self.assertIn(SAID, recording.transcript or '')
                self.assertIn(SAID, recording.call.transcript or '')
                self.assertEqual(recording.call.status, 'voicemail')
                self.assertFalse(recording.transcription_pending)
                self.assertFalse(recording.transcription_error)

    def test_one_voicemail_alone_is_written(self):
        with self.sweep_far_off() as cron_id, self.only(self.recording_ids):
            self._leave_voicemail()
            self.assertEqual(self.work_until_idle(cron_id), 1)
        self._assert_written(1)

    def test_a_repeated_upload_does_not_send_it_again(self):
        self._leave_voicemail()
        with self.committed() as env:
            recording = env['connect.recording'].browse(self.recording_ids)
            # Its text comes from the voicemail job alone.
            recording.transcription_pending = False
            call_id = recording.call.id

        def upload(env):
            recording = env['connect.recording'].browse(self.recording_ids)
            recording.call._freeswitch_show_voicemail(recording)

        self.assert_a_repeat_is_not_sent(call_id, upload)

    def test_five_in_a_row_are_written_while_the_job_runs(self):
        def meanwhile(env):
            # The call record of the message being transcribed is sent again,
            # and the next caller leaves a message.
            sid = self.our_sids()[len(self.recording_ids) - 1]
            with self.job() as again:
                self._call_record(again, sid, duration=18)
            if len(self.recording_ids) < 5:
                self._leave_voicemail(env)

        self.during = [meanwhile] * 5
        with self.sweep_far_off() as cron_id, self.only(self.recording_ids):
            self._leave_voicemail()
            self.assertLessEqual(self.work_until_idle(cron_id), 5)
        self.assertFalse(self.during)
        self._assert_written(5)


@tagged('post_install', '-at_install')
class TestVoicemailsWrittenAlone(TestVoicemailsWritten):

    ALONE = True
    allow_inherited_tests_method = True


@tagged('post_install', '-at_install')
class TestCallRecordAnswer(HttpCase):

    def _post(self, failures):
        """The answer to a call record whose processing raises FAILURES first, and how often it ran."""
        self.env['connect.settings'].sudo().set_param('freeswitch_webhook_token', 'token-1234567890')
        runs = []

        def process(_calls, _data):
            runs.append(1)
            if len(runs) <= len(failures):
                raise failures[len(runs) - 1]

        xml = '<cdr><channel_data><direction>inbound</direction></channel_data><variables>' \
              '<uuid>%s</uuid></variables></cdr>' % uuid4()
        with patch.object(type(self.env['connect.call']), 'on_freeswitch_cdr', process):
            answer = self.url_open('/freeswitch/webhook/cdr', data={'cdr': xml},
                                   headers={'Authorization': 'Bearer token-1234567890'})
        return answer.status_code, len(runs)

    def test_a_concurrent_write_is_replayed_and_not_answered_with_500(self):
        with mute_logger(REPLAY):
            self.assertEqual(self._post([Conflict()]), (200, 2))

    def test_any_other_failure_is_answered_with_500_so_it_is_sent_again(self):
        with self.assertLogs(CDR, 'ERROR'):
            self.assertEqual(self._post([ValueError('broken')]), (500, 1))
