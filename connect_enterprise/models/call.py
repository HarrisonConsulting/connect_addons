import logging
import os
import re
from contextlib import nullcontext

from odoo import api, fields, models

from ..tools import speech_presence

from odoo.addons.connect.models.media_fetch import TransientMediaError
from odoo.addons.connect.models.recording import MAX_TRANSCRIPTION_ATTEMPTS
from odoo.addons.connect.tools.job import job_transaction, run_item, write_result
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import (
    ENQUEUED, PENDING, STARTED, WAIT_DEPENDENCIES, Job, identity_exact)

logger = logging.getLogger(__name__)


class RecordingQueued(TransientMediaError):
    """The recording behind the voicemail is still queued for its own transcription."""

# The address get_attachment_media_url gives a voicemail one of our recordings holds.
OWN_RECORDING_URL = re.compile(r'^/connect/recording/([0-9]+)$')

DEFAULT_TRANSCRIPTION_MODEL = 'whisper-1'
# Seconds before a voicemail looks again for the transcript of its recording,
# by how often it has looked. The last one repeats.
RECORDING_WAITS = (10, 30, 60, 300, 900, 3600)

# A job in one of these states runs, or still will.
LIVE_JOB_STATES = (WAIT_DEPENDENCIES, PENDING, ENQUEUED, STARTED)

TRANSCRIPTION_STATES = [
    ('pending', 'Waiting for transcription'),
    ('transcribed', 'Transcribed'),
    ('no_speech', 'No speech'),
    ('could_not_ascertain', 'Needs listening'),
    ('failed', 'Transcription failed'),
]
SPEECH_PRESENCE = [
    ('speech', 'Speech'),
    ('no_speech', 'No speech'),
    ('could_not_ascertain', 'Could not ascertain'),
]
# What one transcription of one voicemail leaves on the call.
VOICEMAIL_OUTCOME_FIELDS = (
    'voicemail_transcript', 'voicemail_transcription_error', 'voicemail_transcription_state',
    'voicemail_speech_presence', 'voicemail_speech_confidence', 'voicemail_speech_reason',
    'voicemail_speech_evidence', 'voicemail_transcription_date', 'voicemail_transcription_route',
    'voicemail_transcription_requeued',
)


class Call(models.Model):
    _inherit = 'connect.call'

    voicemail_transcript = fields.Text(help='Text transcript of the voicemail.')
    voicemail_transcription_error = fields.Char(help='Why the voicemail could not be transcribed.')
    voicemail_transcription_state = fields.Selection(
        TRANSCRIPTION_STATES, string='Transcription', readonly=True, copy=False,
        help='Where the voicemail stands. Empty means no transcription was ever attempted. '
             '"No speech" is only ever set from the speech check of the transcription route, '
             'never from the text.')
    voicemail_speech_presence = fields.Selection(
        SPEECH_PRESENCE, string='Speech check', readonly=True, copy=False,
        help='Whether the audio holds speech, as determined by the transcription route.')
    voicemail_speech_confidence = fields.Float(
        string='Speech check score', readonly=True, copy=False, digits=(3, 3),
        help='A score from 0 to 1 for the determination. It is not a calibrated probability.')
    voicemail_speech_reason = fields.Char(
        string='Speech check reason', readonly=True, copy=False,
        help='Why the route decided as it did, or why Connect could not read a decision: '
             'route_gave_no_determination, determination_conflict or determination_unreadable.')
    voicemail_speech_evidence = fields.Json(
        string='Speech check evidence', readonly=True, copy=False,
        help='The compact evidence the route returned, where it was read from, and the text '
             'Connect set aside when the voicemail has no speech.')
    voicemail_transcription_date = fields.Datetime(
        string='Last transcription', readonly=True, copy=False,
        help='When the voicemail was last transcribed or failed to be.')
    voicemail_transcription_route = fields.Char(
        string='Transcription route', readonly=True, copy=False,
        help='The transcription model name the audio was sent to. Empty when the '
             'transcript came from the recording behind the voicemail.')

    voicemail_transcription_requeued = fields.Boolean(
        string='Transcription Queued Again', readonly=True, copy=False,
        help='The transcription job of this voicemail was lost and has been queued a second time.')

    def write(self, vals):
        """A call given a different voicemail drops the outcome of the one before.

        A carrier may report one voicemail again. The address it already has
        is left out, so the report queues no second transcription.
        """
        if 'voicemail_url' not in vals:
            return super().write(vals)
        replaced = self.filtered(lambda call: call.voicemail_url != vals['voicemail_url'])
        repeated = {name: value for name, value in vals.items() if name != 'voicemail_url'}
        if not replaced:
            return super().write(repeated)
        # In one write with the new URL, so the queued transcription sees an empty state.
        dropped = {name: False for name in VOICEMAIL_OUTCOME_FIELDS}
        result = super(Call, replaced).write({**dropped, **vals})
        return super(Call, self - replaced).write(repeated) and result

    @api.constrains('voicemail_url')
    def _auto_transcribe_voicemail(self):
        """Queue the transcription of each new voicemail."""
        calls = self.filtered('voicemail_url')
        if not calls:
            return
        if not self.env['connect.settings'].sudo().get_param('openai_api_key'):
            logger.warning('OpenAI key is not set! Voicemail transcription will not be available.')
            return
        calls.filtered(
            lambda call: not (call.voicemail_transcription_state or call.voicemail_transcript
                              or call.voicemail_transcription_error)
        ).sudo().write({'voicemail_transcription_state': 'pending'})
        for call in calls:
            call._delay_voicemail_transcription()

    def _delay_voicemail_transcription(self):
        self.ensure_one()
        self.sudo().with_delay(
            max_retries=MAX_TRANSCRIPTION_ATTEMPTS, identity_key=identity_exact,
            description='Transcribe voicemail of call {}'.format(self.id),
        )._transcribe_voicemail_job()

    def _without_transcription_job(self):
        """The calls here that no live job will transcribe."""
        keys = {call.id: Job(call.sudo()._transcribe_voicemail_job, identity_key=identity_exact).identity_key
                for call in self}
        live = set(self.env['queue.job'].sudo().search([
            ('identity_key', 'in', list(keys.values())), ('state', 'in', LIVE_JOB_STATES),
        ]).mapped('identity_key'))
        return self.filtered(lambda call: keys[call.id] not in live)

    @api.model
    def _recover_lost_voicemail_transcriptions(self, limit=100):
        """Queue again each voicemail that waits for a job that was cancelled or died."""
        lost = self.sudo().search([
            ('voicemail_url', '!=', False),
            '|', ('voicemail_transcription_state', '=', 'pending'),
            ('voicemail_transcription_requested', '=', True),
        ], order='id')._without_transcription_job()
        with job_transaction(self.env):
            for call in lost[:limit]:
                run_item(self.env, call._recover_lost_voicemail_transcription,
                         call._voicemail_recovery_failed)

    def _recover_lost_voicemail_transcription(self):
        """Queue the voicemail once more. One that has its text is not sent, and one lost twice has failed."""
        def store():
            call = self.exists()
            pending = call.voicemail_transcription_state == 'pending'
            if not (pending or call.voicemail_transcription_requested) or not call._without_transcription_job():
                return
            if pending and call.voicemail_transcript:
                call.voicemail_transcription_state = 'transcribed'
                pending = False
            if not pending and not call.voicemail_transcription_requested:
                return
            if call.voicemail_transcription_requeued:
                call.voicemail_transcription_requested = False
                if pending:
                    call._write_voicemail_outcome(
                        None, None, 'The transcription job ended twice without a result')
            else:
                call.voicemail_transcription_requeued = True
                call._delay_voicemail_transcription()

        write_result(self.env, store)

    def _voicemail_recovery_failed(self, error):
        logger.error('The lost transcription of voicemail %s could not be queued again', self.id, exc_info=error)

    @api.model
    def _voicemail_job_running(self, job):
        """True when a job for the same call started before JOB and has not ended.

        The queue drops a second job only while the first one still waits.
        """
        return bool(job.identity_key and job.date_started and self.env['queue.job'].sudo().search_count([
            ('identity_key', '=', job.identity_key), ('state', '=', 'started'), ('id', '!=', job.id),
            '|', ('date_started', '<', job.date_started),
            '&', ('date_started', '=', job.date_started), ('id', '<', job.id)], limit=1))

    def _transcribe_voicemail_job(self):
        """Transcribe a queued voicemail, trying a transient failure again.

        The last attempt, like a run outside the queue, records the failure on
        the call. A voicemail a person asked for gets a summary as well.
        """
        call = self.sudo().exists()
        if not call.voicemail_url or (
                call._voicemail_text_finished() and not call.voicemail_transcription_requested):
            return
        job = self.env['queue.job'].sudo().search(
            [('uuid', '=', self.env.context.get('job_uuid'))], limit=1)
        attempts = job.retry
        retry = bool(job) and attempts + 1 < job.max_retries
        if retry and self._voicemail_job_running(job):
            raise RetryableJobError(
                'Another job transcribes the voicemail of call {}'.format(call.id),
                seconds=RECORDING_WAITS[min(attempts, len(RECORDING_WAITS) - 1)])
        # A job that may commit stores the text apart from the request that made it.
        own = job_transaction(self.env) if job.job_function_id.allow_commit else nullcontext()
        try:
            with own:
                if not call._voicemail_text_finished():
                    call.transcribe_voicemail(retry_transient=retry)
                if call.voicemail_transcription_requested:
                    call._summarize_requested_voicemail()
        except Exception as error:
            recording = self.env['connect.recording']
            if not (retry and recording._is_transient_error(error)):
                raise
            delay = recording._transcription_retry_delay(attempts)
            if isinstance(error, RecordingQueued):
                delay = RECORDING_WAITS[min(attempts, len(RECORDING_WAITS) - 1)]
            raise RetryableJobError(
                'Voicemail transcription of call {} met {}'.format(call.id, type(error).__name__),
                seconds=delay) from error

    def action_transcribe(self):
        """Extend to handle voicemail transcription and summary."""
        self.ensure_one()
        if self.voicemail_url and (not self.recording or self.voicemail_recording_id
                                   or self.voicemail_transcription_error):
            self._request_voicemail_transcription()
            return
        return super().action_transcribe()

    def _voicemail_text_finished(self):
        """True when the audio was heard and is not sent again."""
        self.ensure_one()
        return self.voicemail_transcription_state == 'no_speech' or bool(
            self.voicemail_transcript and not self.voicemail_transcription_error)

    def _voicemail_transcription_finished(self):
        """A transcribed voicemail without a summary still has that to get."""
        return self._voicemail_text_finished() and (
            self.voicemail_transcription_state != 'transcribed' or bool(self.summary))

    def _queue_voicemail_transcription(self):
        """Queue the job of this voicemail, unless one is live already."""
        self.ensure_one()
        if not self._without_transcription_job():
            return
        if self._voicemail_text_finished():
            self.voicemail_transcription_requeued = False
        else:
            self.write({**{name: False for name in VOICEMAIL_OUTCOME_FIELDS},
                        'voicemail_transcription_state': 'pending'})
        self._delay_voicemail_transcription()

    @api.model
    def _transcribe_requested_voicemails(self, limit=20):
        """The queued job of each voicemail writes them."""

    def _summarize_requested_voicemail(self):
        if not self.summary:
            self._summarize_voicemail()

        def store():
            self.exists().write({'voicemail_transcription_requested': False})

        write_result(self.env, store)

    def _summarize_voicemail(self):
        """Generate summary for voicemail transcript using the recording summary pipeline.

        Only a transcribed voicemail has a transcript worth summarising. One with no
        speech, or that needs listening, or that failed, does not.
        """
        self.ensure_one()
        if self.voicemail_transcription_state != 'transcribed' or not self.voicemail_transcript:
            return
        client = self.env['connect.settings'].get_openai_client()
        if not client:
            return
        summary_prompt = self.env['connect.settings'].get_param('summary_prompt')
        recording = self.recording or self.env['connect.recording'].new({
            'call': self.id,
            'partner': self.partner.id,
            'caller_number': self.caller,
            'called_number': self.called,
            'called_user': self.answered_user.id,
        })
        result = recording.make_summary(
            client, summary_prompt, self.voicemail_transcript,
        )
        if result.get('summary'):
            write_result(self.env, lambda: self.exists().write({'summary': result['summary']}))
            logger.info("Generated voicemail summary for call %s", self.id)

    def _recording_transcript(self):
        """The transcript the recording behind this voicemail already holds.

        A recording removed after its transcription leaves that transcript on
        the call.
        """
        self.ensure_one()
        recording = self._voicemail_recording()
        if recording:
            return '' if recording.transcription_error else recording.transcript or ''
        own = OWN_RECORDING_URL.match(self.voicemail_url or '')
        if own and self.transcript_recording_id == int(own.group(1)):
            return self.transcript or ''
        return ''

    def transcribe_voicemail(self, openai_api_key=None, retry_transient=False):
        """Transcribe the voicemail and record the transcript, the speech check and the state.

        A voicemail whose recording has its transcript takes that transcript,
        with no speech check because no audio is sent. With retry_transient, a
        transient service failure is raised and nothing is stored, and a
        recording still queued for its own transcription is waited for.
        """
        self.ensure_one()
        kept = self._recording_transcript()
        if kept:
            self._store_voicemail_outcome({
                **{name: False for name in VOICEMAIL_OUTCOME_FIELDS},
                'voicemail_transcript': kept,
                'voicemail_transcription_state': 'transcribed',
                'voicemail_transcription_date': fields.Datetime.now(),
            })
            return
        if retry_transient and self._voicemail_recording().transcription_pending:
            raise RecordingQueued('The recording behind the voicemail is queued for transcription')
        client = self.env['connect.settings'].get_openai_client()
        if not client:
            self._write_voicemail_outcome(None, None, 'OpenAI client not configured')
            return
        model = DEFAULT_TRANSCRIPTION_MODEL
        text = presence = error = path = None
        try:
            model = self._voicemail_transcription_model()
            # Storage-backend-aware download (core seam, overridden by e.g.
            # connect_s3): serves the stored copy even when the provider
            # original was already deleted.
            path = self._download_voicemail_audio()
            if not path:
                error = 'Voicemail audio not available'
            else:
                # Nothing is added to the request: no language, no extra fields.
                # The route decides how to listen; this side only reads the result.
                with open(path, 'rb') as audio_file:
                    response = client.audio.transcriptions.with_raw_response.create(
                        model=model,
                        file=audio_file,
                        response_format='verbose_json',
                        timestamp_granularities=['segment'],
                    )
                text = self._voicemail_text(response.parse())
                presence = speech_presence.parse(response)
        except Exception as exc:
            if retry_transient and self.env['connect.recording']._is_transient_error(exc):
                raise
            error = self.voicemail_recording_id._analysis_error('Voicemail transcription', exc)
        finally:
            if path and os.path.exists(path):
                os.remove(path)
        self._write_voicemail_outcome(text, presence, error, route=model)

    def _voicemail_transcription_model(self):
        """Use the configurable model when a module offers one, else the default."""
        settings = self.env['connect.settings'].sudo().search([], limit=1)
        if hasattr(settings, 'get_transcription_model'):
            return settings.get_transcription_model() or DEFAULT_TRANSCRIPTION_MODEL
        return DEFAULT_TRANSCRIPTION_MODEL

    @staticmethod
    def _voicemail_text(parsed):
        """The segment texts joined by line, else the plain text of the response."""
        if isinstance(parsed, str):
            return parsed.strip()
        segments = parsed.get('segments') if isinstance(parsed, dict) else getattr(parsed, 'segments', None)
        lines = []
        for segment in segments or []:
            piece = segment.get('text') if isinstance(segment, dict) else getattr(segment, 'text', '')
            piece = (piece or '').strip()
            if piece:
                lines.append(piece)
        if lines:
            return '\n'.join(lines)
        text = parsed.get('text') if isinstance(parsed, dict) else getattr(parsed, 'text', '')
        return (text or '').strip()

    def _write_voicemail_outcome(self, text, presence, error, route=False):
        """Write one outcome through the state rules."""
        self.ensure_one()
        values = speech_presence.derive(text, presence, error)
        evidence = values.get('voicemail_speech_evidence')
        if evidence and evidence.get('connect_suppressed_text'):
            # The text set aside is kept under the same card guard as a transcript.
            masked, _hits = self.env['connect.recording']._mask_card_fields(
                {'transcript': evidence['connect_suppressed_text']}, 'connect.call speech evidence')
            evidence['connect_suppressed_text'] = masked['transcript']
        values['voicemail_transcription_date'] = fields.Datetime.now()
        values['voicemail_transcription_route'] = route
        self._store_voicemail_outcome(values)

    def _store_voicemail_outcome(self, values):
        """Write VALUES, again when a concurrent write refuses them, unless the voicemail was replaced."""
        self.ensure_one()
        url = self.voicemail_url

        def write():
            call = self.exists()
            if not call or call.voicemail_url != url:
                return
            call.write(values)
            call._silence_voicemail_recording()

        write_result(self.env, write)

    def _silence_voicemail_recording(self):
        """Transcribe the recording as well when the voicemail holds card data.

        Its own transcription is what finds the seconds to silence.
        """
        self.ensure_one()
        recording = self._voicemail_recording()
        if (self.voicemail_card_data and recording and not recording.transcription_pending
                and not recording.transcription_error and recording._transcription_wanted()
                and recording._auto_transcribe()):
            recording.transcription_pending = True
            recording._wake_transcription()
