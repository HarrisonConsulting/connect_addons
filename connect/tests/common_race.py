# -*- coding: utf-8 -*-
"""A job and a carrier callback, each in a committed transaction of its own.

The callback arrives while the job waits for its slow request: the double that
stands for the request runs the callback on a second connection and commits it.
"""
import base64
from contextlib import contextmanager
from datetime import timedelta
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from odoo import SUPERUSER_ID, api, fields
from odoo.addons.base.models.ir_cron import IrCron
from odoo.tests import TransactionCase
from odoo.tools import mute_logger

# A callback that would wait for a job's lock is refused instead.
TIMEOUTS = "SET LOCAL lock_timeout = '3s'; SET LOCAL statement_timeout = '20s'"
SAID = 'the caller asked for a visit on Tuesday morning at nine'
WAV = b'RIFF' + bytes(40)


class RaceCase(TransactionCase):

    PARAMS = {}
    # True: the overrides of add-ons outside Connect are left out, as in a
    # database that has only Connect.
    ALONE = False
    TRANSCRIBE = 'connect.cron_transcribe_recordings'

    def setUp(self):
        super().setUp()
        if self.ALONE:
            for name in ('connect.recording', 'connect.settings', 'connect.call'):
                self._leave_out_overrides(name)
        params = {
            'openai_api_key': 'key', 'card_guard': False, 'transcript_calls': False,
            'delete_recording_after_transcription': False, 'delete_provider_recording': False,
            'debug_mode': False, 'recording_storage': 'odoo_filestore', **self.PARAMS}
        Settings = type(self.env['connect.settings'])
        original = Settings.get_param

        def get_param(settings, param, default=False):
            return params[param] if param in params else original(settings, param, default)

        self.startPatcher(patch.object(Settings, 'get_param', get_param))
        self.during = []
        self.transcriber = MagicMock()
        self.transcriber.audio.transcriptions.create.side_effect = self._transcribe
        # The voicemail text asks for the raw response of the same service.
        self.transcriber.audio.transcriptions.with_raw_response.create.side_effect = self._transcribe_raw
        self.transcriber.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='A visit on Tuesday.'))], usage=None)
        self.startPatcher(patch.object(Settings, 'get_openai_client', return_value=self.transcriber))
        if hasattr(Settings, 'is_openai_configured'):
            self.startPatcher(patch.object(Settings, 'is_openai_configured', return_value=True))
        Recording = type(self.env['connect.recording'])
        # An override that wraps the transcription calls this once it is done.
        self.wrapped = None
        if hasattr(Recording, '_enqueue_diarization'):
            self.wrapped = self.startPatcher(patch.object(Recording, '_enqueue_diarization'))
        if hasattr(Recording, 'with_delay'):
            # A queue job would outlive the test.
            self.startPatcher(patch.object(type(self.env['connect.call']), 'with_delay'))
        if 'connect.transcription_rule' in self.env:
            self.startPatcher(patch.object(
                type(self.env['connect.transcription_rule']), 'check_rules', return_value=True))
        self.tag = uuid4().hex
        self.addCleanup(self._remove)

    def _leave_out_overrides(self, name):
        classes = type(self.env[name])._model_classes__
        for index, cls in enumerate(classes):
            # A plain Python base of the model carries no name.
            if getattr(cls, '_name', None) != name or cls._module.startswith('connect'):
                continue
            for attribute, value in list(vars(cls).items()):
                if callable(value) and not attribute.startswith('__') and any(
                        attribute in vars(below) for below in classes[index + 1:]):
                    delattr(cls, attribute)
                    self.addCleanup(setattr, cls, attribute, value)

    @contextmanager
    def committed(self):
        with self.registry.cursor() as cr:
            cr.execute(TIMEOUTS)
            yield api.Environment(cr, SUPERUSER_ID, {})

    @contextmanager
    def refused_once(self, model, method):
        """METHOD ends on a row another transaction has changed, the first time it runs.

        The database refuses that write and the transaction with it. Yields
        the list of runs.
        """
        with self.committed() as env:
            row = env['res.partner'].create({'name': self.tag}).id
        Model = type(self.env[model])
        original = getattr(Model, method)
        runs = []
        change = 'UPDATE res_partner SET comment = %s WHERE id = %s'

        def step(records, *args, **kwargs):
            result = original(records, *args, **kwargs)
            runs.append(1)
            if len(runs) == 1:
                records.env.flush_all()
                with self.committed() as env:
                    env.cr.execute(change, ['theirs', row])
                records.env.cr.execute(change, ['ours', row])
            return result

        try:
            with patch.object(Model, method, step), mute_logger('odoo.sql_db', 'odoo.service.model'):
                yield runs
        finally:
            with self.committed() as env:
                env['res.partner'].browse(row).unlink()

    @contextmanager
    def job(self):
        """The environment a cron runs in."""
        with self.registry.cursor() as cr:
            yield api.Environment(cr, SUPERUSER_ID, {})

    def arrive(self):
        """Deliver the next waiting callback, as another request does."""
        if self.during:
            with self.committed() as env:
                self.during.pop(0)(env)

    def _transcribe(self, **_kwargs):
        self.arrive()
        return SimpleNamespace(
            segments=[SimpleNamespace(text=SAID, start=0.0, end=4.0)], words=[], text=SAID, duration=4.0)

    def _transcribe_raw(self, **_kwargs):
        answer = self._transcribe()
        return SimpleNamespace(headers={}, parse=lambda: answer)

    def times_sent(self):
        """How often audio went to the transcriber, whichever job sent it."""
        audio = self.transcriber.audio.transcriptions
        return audio.create.call_count + audio.with_raw_response.create.call_count

    def voicemail_text(self, call_id):
        """Run the queued job that writes the text of the call's voicemail, as a queue worker does.

        Returns False when the job asks to be run again later. Without the
        add-on that has this job there is nothing to do.
        """
        if not hasattr(type(self.env['connect.call']), '_transcribe_voicemail_job'):
            return True
        from odoo.addons.queue_job.exception import RetryableJobError
        from odoo.addons.queue_job.job import Job, identity_exact

        def audio(_call):
            with NamedTemporaryFile(delete=False, suffix='.wav') as file:
                file.write(WAV)
            return file.name

        with self.committed() as env:
            job = Job(env['connect.call'].browse(call_id)._transcribe_voicemail_job, max_retries=8,
                      identity_key=identity_exact)
            job.store()
            job.set_started()
            job.store()
            uuid = job.uuid
        try:
            with self.job() as env, patch.object(
                    type(env['connect.call']), '_download_voicemail_audio', audio):
                call = env['connect.call'].browse(call_id)
                try:
                    call.with_context(job_uuid=uuid)._transcribe_voicemail_job()
                except RetryableJobError:
                    env.cr.rollback()
                    return False
            return True
        finally:
            with self.committed() as env:
                env.cr.execute('DELETE FROM queue_job WHERE uuid = %s', [uuid])

    def texts_queued(self):
        """How often the job that writes a voicemail's text was queued. None without that job."""
        Call = type(self.env['connect.call'])
        if not hasattr(Call, '_transcribe_voicemail_job'):
            return None
        return Call.with_delay.return_value._transcribe_voicemail_job.call_count

    def assert_a_repeat_is_not_sent(self, call_id, repeat):
        """Report the call's voicemail again while its text is being written, and then once more."""
        self.assertIn(self.texts_queued(), (1, None))
        self.during = [repeat]
        self.assertTrue(self.voicemail_text(call_id))
        with self.committed() as env:
            repeat(env)
        self.assertIn(self.texts_queued(), (1, None), 'a repeated report queued the text again')
        self.assertEqual(self.times_sent(), 1)
        self.assertFalse(self.during, 'the repeated report never arrived')

    def assert_voicemail_sent_once(self, call_id):
        self.assertEqual(self.times_sent(), 1)
        self.assertFalse(self.during, 'the callback never arrived')
        with self.committed() as env:
            call = env['connect.call'].browse(call_id)
            if 'voicemail_transcription_state' in call._fields:
                self.assertEqual(call.voicemail_transcription_state, 'transcribed')
                self.assertIn(SAID, call.voicemail_transcript)
            else:
                self.assertIn(SAID, call.transcript)

    def call_values(self):
        return {'direction': 'incoming', 'status': 'in-progress',
                'caller': '+15550100', 'called': '+15550101'}

    def committed_recording(self, linked=True, channel=None, **values):
        """A committed recording of ours, waiting to be transcribed. Returns its id."""
        with self.committed() as env:
            if linked:
                call = env['connect.call'].create(self.call_values())
                leg = env['connect.channel'].create({
                    'call': call.id, 'sid': values.get('call_sid') or self.tag, 'status': 'in-progress',
                    'technical_direction': 'inbound', **(channel or {})})
                values.update(call=call.id, channel=leg.id)
            recording = env['connect.recording'].with_context(skip_transcription=True).create({
                'sid': self.tag, 'call_sid': self.tag, 'status': 'completed',
                'recording_attachment': base64.b64encode(WAV), 'recording_filename': 'a.wav',
                'transcription_pending': True, **values})
            # Past the time a recording waits for its call.
            env.flush_all()
            env.cr.execute("UPDATE connect_recording SET create_date = create_date - interval '5 minutes' "
                           "WHERE id = %s", [recording.id])
            return recording.id

    def our_calls(self, env):
        return env['connect.channel'].search([('sid', 'in', self.our_sids())]).call

    def our_sids(self):
        return [self.tag]

    def _remove(self):
        with self.committed() as env:
            calls = self.our_calls(env)
            recordings = env['connect.recording'].search(
                ['|', ('call_sid', 'in', self.our_sids()), ('call', 'in', calls.ids)])
            calls |= recordings.call
            recordings.unlink()
            (calls.channels | env['connect.channel'].search([('sid', 'in', self.our_sids())])).unlink()
            calls.exists().unlink()

    def transcribe_in_one_transaction(self, recording_id):
        """Transcribe with the slow request and the write in a single transaction."""
        with self.job() as env, mute_logger('odoo.sql_db'):
            try:
                env['connect.recording'].browse(recording_id)._process_pending_transcription()
                env.flush_all()
            finally:
                env.cr.rollback()

    def transcribe(self, recording_id):
        with self.job() as env:
            with self.only(recording_id):
                env['connect.recording']._cron_transcribe_recordings()

    @contextmanager
    def only(self, recording_ids):
        """Every transcription run in this block keeps to these recordings."""
        Recording = type(self.env['connect.recording'])
        Call = type(self.env['connect.call'])
        if hasattr(Call, '_recover_lost_voicemail_transcriptions'):
            # The sweep would queue the lost voicemails of the whole database.
            self.startPatcher(patch.object(Call, '_recover_lost_voicemail_transcriptions'))
        with patch.object(Recording, 'search', autospec=True,
                          side_effect=self._only(recording_ids, Recording.search)):
            yield

    @contextmanager
    def sweep_far_off(self):
        """The transcription cron is on and its own schedule is a day away. Yields its id."""
        with self.committed() as env:
            cron = env.ref(self.TRANSCRIBE)
            before = {'active': cron.active, 'nextcall': cron.nextcall}
            cron.write({'active': True, 'nextcall': fields.Datetime.now() + timedelta(days=1)})
            env['ir.cron.trigger'].search([('cron_id', '=', cron.id)]).unlink()
        try:
            yield cron.id
        finally:
            with self.committed() as env:
                env['ir.cron.trigger'].search([('cron_id', '=', cron.id)]).unlink()
                env['ir.cron'].browse(cron.id).write(before)

    def work_until_idle(self, cron_id):
        """Do what a cron worker does while the cron is due. Returns how often it ran."""
        for runs in range(20):
            with self.registry.cursor() as cr:
                if cron_id not in [job['id'] for job in IrCron._get_all_ready_jobs(cr)]:
                    cr.execute('SELECT failure_count FROM ir_cron WHERE id = %s', [cron_id])
                    self.assertEqual(cr.fetchone()[0], 0, 'the job failed')
                    return runs
                job = IrCron._acquire_one_job(cr, cron_id)
                self.registry['ir.cron']._process_job(cr, job)
        self.fail('the job never came to rest')

    def _only(self, recording_id, search):
        """Keep the job to this test's recordings, whatever else the database holds."""
        if isinstance(recording_id, int):
            recording_id = [recording_id]

        def limited(records, domain, *args, **kwargs):
            if isinstance(domain, list) and ('transcription_pending', '=', True) in domain:
                domain = domain + [('id', 'in', list(recording_id))]
            return search(records, domain, *args, **kwargs)
        return limited

    def assert_transcribed(self, recording_id, times=1):
        with self.committed() as env:
            recording = env['connect.recording'].browse(recording_id)
            self.assertIn(SAID, recording.transcript or '')
            self.assertIn(SAID, recording.call.transcript or '')
            self.assertFalse(recording.transcription_pending)
            self.assertFalse(recording.transcription_error)
        self.assertEqual(self.times_sent(), times)
        self.assertFalse(self.during, 'the callback never arrived')
        self.assert_route()

    def assert_route(self):
        """The transcription went through the other add-ons' overrides, or past them when alone."""
        if self.wrapped:
            self.assertEqual(self.wrapped.called, not self.ALONE)
