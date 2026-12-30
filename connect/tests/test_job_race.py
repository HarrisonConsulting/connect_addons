# -*- coding: utf-8 -*-
"""A background job keeps its result when a callback changes the same recording."""
from datetime import timedelta
from unittest.mock import patch

from psycopg2.errors import SerializationFailure

from odoo import fields
from odoo.tests import tagged
from odoo.tools import mute_logger

from ..tools.job import WRITE_TRIES, job_transaction, run_item, write_result
from .common_race import SAID, RaceCase
from .test_cron_wake import CronWakeCase


@tagged('post_install', '-at_install')
class TestTranscriptionRace(RaceCase):

    def _change(self, recording_id, **values):
        return lambda env: env['connect.recording'].browse(recording_id).write(values)

    def test_a_transcript_outlives_a_callback_that_changes_the_recording(self):
        recording_id = self.committed_recording()
        self.during = [self._change(recording_id, duration=41)]
        self.transcribe(recording_id)
        self.assert_transcribed(recording_id)
        with self.committed() as env:
            self.assertEqual(env['connect.recording'].browse(recording_id).duration, 41)

    def test_one_transaction_loses_the_transcript(self):
        recording_id = self.committed_recording()
        self.during = [self._change(recording_id, duration=41)]
        with self.assertRaises(SerializationFailure):
            self.transcribe_in_one_transaction(recording_id)
        with self.committed() as env:
            self.assertFalse(env['connect.recording'].browse(recording_id).transcript)

    def test_the_rest_of_the_batch_is_transcribed_in_the_same_run(self):
        first = self.committed_recording()
        with self.committed() as env:
            second = env['connect.recording'].browse(first).with_context(skip_transcription=True).copy({
                'sid': self.tag + '-2', 'call_sid': self.tag, 'status': 'completed',
                'recording_attachment': env['connect.recording'].browse(first).recording_attachment,
                'recording_filename': 'b.wav', 'transcription_pending': True}).id
        # Each one changes while its own transcription runs, whichever goes first.
        self.during = [self._change([first, second], duration=seconds) for seconds in (41, 42)]
        self.transcribe([first, second])
        with self.committed() as env:
            for recording in env['connect.recording'].browse([first, second]):
                self.assertIn(SAID, recording.transcript or '')
                self.assertFalse(recording.transcription_pending)
        self.assertEqual(self.transcriber.audio.transcriptions.create.call_count, 2)

    def test_text_a_provider_delivers_during_the_work_stays(self):
        recording_id = self.committed_recording()
        self.during = [self._change(recording_id, transcript='From the provider')]
        self.transcribe(recording_id)
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertEqual(recording.transcript, 'From the provider')
            self.assertFalse(recording.transcription_pending)

    def test_a_transcript_refused_at_every_try_is_stored_by_the_next_run(self):
        recording_id = self.committed_recording()
        Recording = type(self.env['connect.recording'])
        store = Recording._store_transcription

        def refused(recording, *args):
            # The transaction has read the row when the callback changes it.
            recording.env.cr.execute('SELECT 1')
            self.arrive()
            return store(recording, *args)

        self.during = [lambda env: None] + [
            self._change(recording_id, duration=seconds) for seconds in range(1, WRITE_TRIES + 1)]
        with patch.object(Recording, '_store_transcription', refused), \
                patch('odoo.addons.connect.tools.job.time.sleep'), \
                self.assertLogs('odoo.addons.connect.models.recording', 'WARNING'), \
                mute_logger('odoo.sql_db'):
            self.transcribe(recording_id)
        self.assertFalse(self.during)
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertFalse(recording.transcript)
            self.assertFalse(recording.transcription_error)
            self.assertTrue(recording.transcription_pending)
            self.assertTrue(recording.unstored_transcription)
        self.transcribe(recording_id)
        self.assert_transcribed(recording_id)
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertFalse(recording.unstored_transcription)
            self.assertIn('Tuesday', recording.summary)

    def test_a_wake_that_arrives_while_the_job_runs_is_not_lost(self):
        recording_ids = []

        def another(env):
            first = env['connect.recording'].browse(recording_ids)
            recording_ids.append(env['connect.recording'].with_context(skip_transcription=True).create({
                'sid': self.tag + '-2', 'call_sid': self.tag, 'status': 'completed', 'call': first.call.id,
                'recording_attachment': first.recording_attachment, 'recording_filename': 'b.wav',
                'transcription_pending': True}).id)

        self.during = [another]
        with self.sweep_far_off() as cron_id, self.only(recording_ids):
            recording_ids.append(self.committed_recording())
            self.assertEqual(self.work_until_idle(cron_id), 2)
        self.assertEqual(len(recording_ids), 2)
        self.assertEqual(self.transcriber.audio.transcriptions.create.call_count, 2)
        with self.committed() as env:
            for recording in env['connect.recording'].browse(recording_ids):
                self.assertIn(SAID, recording.transcript or '')

    def test_a_write_is_repeated_and_the_slow_work_is_not(self):
        recording_id = self.committed_recording()
        slow, writes = [], []
        with self.job() as env, mute_logger('odoo.sql_db'):
            recording = env['connect.recording'].browse(recording_id)

            def store():
                writes.append(recording.duration)
                self.arrive()
                recording.write({'summary': 'ours'})

            def work():
                slow.append(1)
                write_result(env, store)

            self.during = [self._change(recording_id, duration=41)]
            with job_transaction(env):
                self.assertTrue(run_item(env, work, self.fail))
        self.assertEqual((len(slow), writes), (1, [0, 41]))
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertEqual((recording.duration, 'ours' in recording.summary), (41, True))

    def test_an_item_that_fails_is_recorded_and_the_next_one_runs(self):
        recording_id = self.committed_recording()
        done = []
        with self.job() as env, mute_logger('odoo.sql_db'):
            recording = env['connect.recording'].browse(recording_id)

            def broken():
                env.cr.execute('SELECT no_such_column')

            with job_transaction(env):
                self.assertFalse(run_item(
                    env, broken, lambda error: recording.write({'transcription_error': type(error).__name__})))
                self.assertTrue(run_item(env, lambda: done.append(1), self.fail))
        self.assertEqual(done, [1])
        with self.committed() as env:
            self.assertEqual(
                env['connect.recording'].browse(recording_id).transcription_error, 'UndefinedColumn')

    def test_silencing_outlives_a_callback(self):
        recording_id = self.committed_recording(transcription_pending=False)
        with self.committed() as env:
            env['connect.recording'].browse(recording_id).with_context(recording_redaction=True).write(
                {'redaction_state': 'pending'})

        def silence(payload, _spans, fill='tone'):
            self.arrive()
            return payload + b'silenced'

        self.during = [self._change(recording_id, duration=41)]
        with self.job() as env:
            Recording = type(env['connect.recording'])
            recording = env['connect.recording'].browse(recording_id)
            with patch.object(Recording, '_redaction_spans', autospec=True, return_value=[(0, 500)]), \
                    patch.object(Recording, '_redaction_summary', autospec=True, return_value='Silenced'), \
                    patch('odoo.addons.connect.models.recording.silence_wav_spans', side_effect=silence), \
                    job_transaction(env):
                self.assertTrue(run_item(env, recording._redact_stored_audio, recording._silencing_raised))
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertEqual((recording.redaction_state, recording.duration), ('silenced', 41))

    def _await_silencing(self, recording_id):
        with self.committed() as env:
            env['connect.recording'].browse(recording_id).with_context(recording_redaction=True).write(
                {'redaction_state': 'pending'})

    def _silence(self, recording_id):
        with self.job() as env, job_transaction(env):
            recording = env['connect.recording'].browse(recording_id)
            return run_item(env, recording._redact_stored_audio, recording._silencing_raised)

    def test_a_pause_mark_that_arrives_while_there_was_nothing_to_silence_is_kept(self):
        recording_id = self.committed_recording(transcription_pending=False)
        self._await_silencing(recording_id)
        Recording = type(self.env['connect.recording'])
        read = Recording._redaction_spans

        for arrives_before_read in range(2):
            # The mark lands after the spans were read: once before the outcome
            # is written, once within the write itself.
            reads = []

            def spans(recording):
                found = read(recording)
                if recording.id == recording_id:
                    reads.append(found)
                    if len(reads) == arrives_before_read + 1:
                        self.arrive()
                return found

            def mark(env):
                recording = env['connect.recording'].browse(recording_id)
                env['connect.recording.mark'].create({
                    'call': recording.call.id, 'kind': 'stop', 'occurred_at': recording.start_time})

            with self.committed() as env:
                recording = env['connect.recording'].browse(recording_id)
                env['connect.recording.mark'].search([('call', '=', recording.call.id)]).unlink()
                recording.with_context(recording_redaction=True).write({
                    'start_time': fields.Datetime.now(), 'redaction_state': 'pending',
                    'redaction_next_at': fields.Datetime.now() - timedelta(minutes=1)})
            self.during = [mark]
            with patch.object(Recording, '_redaction_spans', spans), mute_logger('odoo.sql_db'):
                self.assertTrue(self._silence(recording_id))
            self.assertFalse(self.during)
            with self.committed() as env:
                recording = env['connect.recording'].browse(recording_id)
                self.assertTrue(recording._redaction_spans())
                self.assertEqual(recording.redaction_state, 'pending')

    def test_a_recording_deleted_while_it_is_silenced_stays_deleted(self):
        recording_id = self.committed_recording(transcription_pending=False)
        self._await_silencing(recording_id)
        Recording = type(self.env['connect.recording'])

        def silence(payload, _spans, fill='tone'):
            self.arrive()
            return payload + b'silenced'

        self.during = [lambda env: env['connect.recording'].browse(recording_id).unlink()]
        with patch.object(Recording, '_redaction_spans', return_value=[(0, 500)]), \
                patch.object(Recording, '_redaction_summary', return_value='Silenced'), \
                patch('odoo.addons.connect.models.recording.silence_wav_spans', side_effect=silence), \
                mute_logger('odoo.sql_db'):
            self.assertTrue(self._silence(recording_id))
        self.assertFalse(self.during)
        with self.committed() as env:
            self.assertFalse(env['connect.recording'].browse(recording_id).exists())
            self.assertFalse(env['ir.attachment'].search([
                ('res_model', '=', 'connect.recording'), ('res_id', '=', recording_id),
                ('res_field', '=', 'recording_attachment')]))

    def test_a_recording_silenced_meanwhile_stays_in_the_carrier_delete_queue(self):
        recording_id = self.committed_recording(transcription_pending=False, provider_delete_pending=True)
        self._await_silencing(recording_id)
        Recording = type(self.env['connect.recording'])
        ready = Recording._provider_delete_ready
        answers = []

        def asked(recording):
            answers.append(ready(recording))
            self.arrive()
            return answers[-1]

        self.during = [lambda env: env['connect.recording'].browse(recording_id).with_context(
            recording_redaction=True).write({'redaction_state': 'silenced'})]
        with self.job() as env, patch.object(Recording, '_provider_delete_ready', asked), \
                patch.object(Recording, '_ingest_archive_copy', return_value=False), job_transaction(env):
            recording = env['connect.recording'].browse(recording_id)
            self.assertTrue(run_item(env, recording._work_carrier_copy, recording._carrier_copy_kept))
        self.assertEqual(answers, [False, True])
        with self.committed() as env:
            self.assertTrue(env['connect.recording'].browse(recording_id).provider_delete_pending)

    def test_a_carrier_delete_outlives_a_callback(self):
        recording_id = self.committed_recording(transcription_pending=False, provider_delete_pending=True)
        self.during = [self._change(recording_id, duration=41)]

        def delete(_recording):
            self.arrive()
            return True

        with self.job() as env:
            recording = env['connect.recording'].browse(recording_id)
            Recording = type(recording)
            with patch.object(Recording, '_provider_owns_copy', autospec=True, return_value=True), \
                    patch.object(Recording, '_provider_delete_enabled', autospec=True, return_value=True), \
                    patch.object(Recording, '_verify_archive_copy', autospec=True), \
                    patch.object(Recording, '_provider_delete_copy', autospec=True, side_effect=delete), \
                    job_transaction(env):
                self.assertTrue(run_item(env, recording._work_carrier_copy, recording._carrier_copy_kept))
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertTrue(recording.provider_deleted_at)
            self.assertFalse(recording.provider_delete_error)
            self.assertEqual(recording.duration, 41)


@tagged('post_install', '-at_install')
class TestTranscriptionRaceAlone(TestTranscriptionRace):

    ALONE = True
    allow_inherited_tests_method = True


@tagged('post_install', '-at_install')
class TestTranscriptionSettles(CronWakeCase):

    XMLID = 'connect.cron_transcribe_recordings'

    def _recording(self, **values):
        return self.env['connect.recording'].with_context(skip_transcription=True).create(
            dict({'status': 'completed', 'transcription_pending': True}, **values))

    def _call(self):
        return self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'completed', 'caller': '+15550100', 'called': '+15550101'})

    def test_a_recording_without_a_call_wakes_the_job_later(self):
        before = self._triggers(self.XMLID)
        started = fields.Datetime.now()
        self._recording()
        waits = [trigger.call_at - started for trigger in self._new_triggers(self.XMLID, before)]
        self.assertTrue(waits)
        self.assertGreaterEqual(min(waits), timedelta(seconds=29))

    def test_the_callback_that_links_the_call_wakes_the_job(self):
        recording = self._recording()
        before = self._triggers(self.XMLID)
        recording.write({'call': self._call().id})
        new = self._new_triggers(self.XMLID, before)
        self.assertTrue(new)
        self.assertLessEqual(new[0].call_at, fields.Datetime.now())

    def test_the_job_leaves_a_recording_that_has_no_call_yet(self):
        recording = self._recording()
        self.env.flush_all()
        with patch.object(type(recording), '_process_pending_transcription', autospec=True) as work, \
                patch.object(type(self.env['ir.cron']), '_commit_progress', autospec=True, return_value=60.0):
            self.env.cr.execute('UPDATE connect_recording SET create_date = %s WHERE id = %s',
                                [fields.Datetime.now(), recording.id])
            self.env['connect.recording']._cron_transcribe_recordings()
            self.assertNotIn(recording, [call.args[0] for call in work.call_args_list])
            self.env.cr.execute('UPDATE connect_recording SET create_date = %s WHERE id = %s',
                                [fields.Datetime.now() - timedelta(minutes=2), recording.id])
            recording.invalidate_recordset()
            self.env['connect.recording']._cron_transcribe_recordings()
            self.assertIn(recording, [call.args[0] for call in work.call_args_list])
