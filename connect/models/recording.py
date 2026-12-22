import base64
import io
import logging
import mimetypes
import os
import re
import wave
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from tempfile import NamedTemporaryFile

from odoo import _, fields, models, api, SUPERUSER_ID
from odoo.exceptions import AccessError, ValidationError

from .carrier_copy import PROVIDER_DELETE_BATCH, redact_urls
from .media_fetch import RECORDING_MAX_BYTES, audio_content_type, fetch_trusted_media, sniffed_audio_type
from .media_html import audio_player, placeholder

logger = logging.getLogger(__name__)

# A transcript with fewer words than this is not worth summarizing: the model
# only answers "the transcript is too short to summarize", which then lands in
# every linked chatter as noise.
MIN_SUMMARY_WORDS = 8
TIMESTAMP_RE = re.compile(r'\b\d{1,2}:\d{2}:\d{2}\b')
# Wait before the redaction cron tries a failed recording again, by failed
# attempts so far. The last step repeats.
REDACTION_BACKOFF = (
    timedelta(minutes=5),
    timedelta(minutes=30),
    timedelta(hours=2),
    timedelta(hours=12),
    timedelta(hours=24),
)


def silence_wav_spans(wav_bytes, spans):
    """Zero the samples that fall inside ``spans``.

    Each span is ``(start_ms, end_ms)``. ``end_ms`` of None runs to the end
    of the file. The result is a wav with the same parameters.
    """
    source = io.BytesIO(wav_bytes)
    with wave.open(source, 'rb') as reader:
        params = reader.getparams()
        frames = bytearray(reader.readframes(reader.getnframes()))
    width = params.sampwidth * params.nchannels
    rate = params.framerate or 1
    total = len(frames)

    def _byte(ms):
        if ms is None:
            return total
        sample = int(rate * (ms / 1000.0))
        return max(0, min(total, sample * width))

    for start_ms, end_ms in spans:
        start = _byte(start_ms)
        end = _byte(end_ms)
        if end <= start:
            continue
        start -= start % width
        frames[start:end] = b'\x00' * (end - start)
    out = io.BytesIO()
    with wave.open(out, 'wb') as writer:
        writer.setparams(params)
        writer.writeframes(bytes(frames))
    return out.getvalue()


class Recording(models.Model):
    _name = 'connect.recording'
    _description = 'Recording'
    _inherit = ['mail.thread', 'mail.activity.mixin', 'connect.carrier.copy']
    _rec_name = 'id'
    _archive_field = 'recording_attachment'
    _provider_delete_setting = 'delete_provider_recording'
    _order = 'id desc'

    _TRANSCRIPTION_MODEL = 'whisper-1'
    _TRANSCRIPTION_PRICE_PER_MINUTE = Decimal('0.006')
    _TRANSCRIPTION_PRICE_QUANTUM = Decimal('0.000001')

    call = fields.Many2one('connect.call', ondelete='set null', help='Call this recording belongs to.')
    channel = fields.Many2one('connect.channel', ondelete='set null',
        help='Call leg this recording belongs to.')
    partner = fields.Many2one('res.partner', ondelete='set null',
        help='Contact the recorded call is linked to.')
    sid = fields.Char('SID', readonly=True, help='Identifier the carrier gave the recording.')
    call_sid = fields.Char(string='Channel SID', readonly=True,
        help='Identifier of the call leg that was recorded.')
    caller_user = fields.Many2one(related='call.caller_user', store=True, readonly=False)
    called_user = fields.Many2one('res.users', ondelete='set null', help='User who was called.')
    users = fields.Many2many('res.users', compute='_compute_users', string='Users',
        help='Users who took part in the recorded call.')
    caller_number = fields.Char(help='Number the recorded call came from.')
    called_number = fields.Char(help='Number the recorded call went to.')
    media_url = fields.Char(help='Address the recording is downloaded from.')
    recording_filename = fields.Char(readonly=True, help='File name of the stored recording.')
    recording_attachment = fields.Binary(attachment=True, readonly=True, help='Stored copy of the recording.')
    price = fields.Char(help='Cost the carrier reported for the recording.')
    price_unit = fields.Char(help='Currency of the recording cost.')
    source = fields.Char(help='What started the recording, as the carrier reports it.')
    duration = fields.Integer(help='Length of the recording in seconds.')
    duration_human = fields.Char(compute='_get_duration_human',
        help='Length of the recording, written as minutes and seconds.')
    start_time = fields.Datetime(help='When the recording started.')
    status = fields.Char(help='Recording status the carrier reported.')
    recording_widget = fields.Html(compute='_get_recording_widget', string='Recording', sanitize=False,
        help='Player for the recording.')
    transcript = fields.Text(help='Text transcript of the recording.')
    transcription_token = fields.Char(
        help='One-time token that matches the transcription callback to this recording.')
    transcription_error = fields.Char(
        string='Transcript failed',
        help='Why this recording could not be transcribed.',
    )
    # Work-queue flag for the transcription cron. Set on create() when
    # transcript_calls is enabled; the cron picks these up out of the
    # request path (see _cron_transcribe_recordings).
    transcription_pending = fields.Boolean(default=False, copy=False,
        help='Set while a transcription has been requested and not yet returned.')
    transcription_price = fields.Char(help='Cost the provider reported for the transcription.')
    summary = fields.Html(help='Summary of the recorded conversation.')
    list_view_summary = fields.Html(compute='_get_list_view_summary',
        help='Short summary shown in the recordings list.')
    redaction_note = fields.Char(
        help='What the last silencing attempt did, or why it could not finish. '
             'Display text; the state is redaction_state.',
    )
    redaction_state = fields.Selection(
        [
            ('none', 'No pause or stop'),
            ('pending', 'Not yet silenced'),
            ('silenced', 'Silenced'),
            ('failed', 'Silencing failed, retrying'),
        ],
        default='none', index=True, readonly=True, copy=False, tracking=True,
        help='none: no pause or stop stretch. pending: stretches the kept copies '
             'do not yet silence; audio is archived and served meanwhile. '
             'silenced: every audio copy we keep is silenced to the current marks. '
             'failed: the last attempt failed and retries on a backoff; audio is '
             'archived and served meanwhile.',
    )
    redaction_pending_since = fields.Datetime(
        readonly=True, copy=False, help='When silencing became due.')
    redaction_silenced_at = fields.Datetime(
        readonly=True, copy=False,
        help='When every kept copy was last confirmed silenced.')
    redaction_next_at = fields.Datetime(
        readonly=True, copy=False, index=True,
        help='When the redaction cron next tries.')
    redaction_attempts = fields.Integer(
        readonly=True, copy=False,
        help='Failed silencing attempts since the last success. Never counted '
             'against archive or carrier retries.')

    def _redaction_spans(self):
        self.ensure_one()
        marks = self.env['connect.recording.mark'].sudo().search([
            ('call', '=', self.call.id),
        ]) if self.call else self.env['connect.recording.mark']
        if self.channel:
            marks = marks.filtered(
                lambda mark: not mark.channel or mark.channel == self.channel)
        duration_ms = (self.duration or 0) * 1000 or None
        anchor = self.start_time or (
            self.channel.create_date if self.channel else None)

        class _Point:
            def __init__(self, kind, offset_ms):
                self.kind = kind
                self.offset_ms = offset_ms

        points = []
        for mark in marks:
            offset = mark.offset_ms or 0
            if anchor and mark.occurred_at:
                offset = max(0, int((mark.occurred_at - anchor).total_seconds() * 1000))
            points.append(_Point(mark.kind, offset))
        return self.env['connect.recording.mark'].spans_ms(points, duration_ms)

    def _read_audio_bytes(self):
        """The attachment bytes, else what the storage seam holds for this recording.

        The attachment is the latest write, so a storage copy that lags behind
        it never stands in for it.
        """
        self.ensure_one()
        if self.recording_attachment:
            return base64.b64decode(self.recording_attachment)
        return self._download_recording_bytes()

    def _mark_redaction_pending(self):
        """Flag recordings whose marks call for silencing and wake the redaction cron.

        A recording with pause or stop stretches that is not already pending
        becomes pending. One left with no stretch drops back to none. Nothing
        here reads audio, so a request that rewrites a recording stays fast.
        """
        now = fields.Datetime.now()
        due = self.browse()
        for rec in self:
            has_spans = bool(rec._redaction_spans())
            if has_spans and rec.redaction_state != 'pending':
                due |= rec
            elif not has_spans and rec.redaction_state in ('pending', 'failed'):
                rec.with_context(recording_redaction=True).write({
                    'redaction_state': 'none',
                    'redaction_next_at': False,
                })
                rec._queue_provider_delete()
        if due:
            due.with_context(recording_redaction=True).write({
                'redaction_state': 'pending',
                'redaction_pending_since': now,
                'redaction_attempts': 0,
                'redaction_next_at': now,
            })
            self._trigger_redaction_cron()

    def _trigger_redaction_cron(self):
        cron = self.env.ref('connect.cron_redact_recordings', raise_if_not_found=False)
        if cron:
            cron._trigger()

    def _redaction_copies_current(self):
        """True when every copy we keep carries the silenced bytes.

        A storage module that keeps its own copy answers for it.
        """
        self.ensure_one()
        return True

    def _redaction_failed(self, note):
        """Record a failed attempt, and when the cron may try again."""
        self.ensure_one()
        attempts = self.redaction_attempts + 1
        step = REDACTION_BACKOFF[min(attempts - 1, len(REDACTION_BACKOFF) - 1)]
        self.with_context(recording_redaction=True).write({
            'redaction_state': 'failed',
            'redaction_note': note[:200],
            'redaction_attempts': attempts,
            'redaction_next_at': fields.Datetime.now() + step,
        })

    def _redact_stored_audio(self):
        """Silence pause and stop spans on the copy we keep.

        Provider pause is attempted separately. This is what makes the copy
        match the marks when the provider kept recording. It records its
        outcome in redaction_state and never raises for a bad or missing copy.
        """
        for rec in self:
            spans = rec._redaction_spans()
            if not spans:
                if rec.redaction_state != 'none':
                    rec.with_context(recording_redaction=True).write({
                        'redaction_state': 'none', 'redaction_next_at': False})
                    rec._queue_provider_delete()
                continue
            if not (rec.media_url or rec._archive_available()):
                rec._redaction_failed('No audio to silence yet')
                continue
            try:
                payload = rec._read_audio_bytes()
            except Exception as error:
                rec._redaction_failed('Could not fetch audio to redact: {}'.format(
                    redact_urls(str(error))))
                continue
            if not payload:
                rec._redaction_failed('No audio to silence yet')
                continue
            if not payload.startswith(b'RIFF'):
                rec._redaction_failed('Audio is not wav; marks are kept for a later redact.')
                continue
            try:
                redacted = silence_wav_spans(payload, spans)
            except (wave.Error, EOFError) as error:
                rec._redaction_failed('Could not read wav: {}'.format(error))
                continue
            rec.with_context(recording_redaction=True).write({
                'recording_attachment': base64.b64encode(redacted),
                'redaction_note': 'Silenced {} span(s) on the kept copy.'.format(len(spans)),
            })
            if rec._redaction_copies_current():
                rec.with_context(recording_redaction=True).write({
                    'redaction_state': 'silenced',
                    'redaction_silenced_at': fields.Datetime.now(),
                    'redaction_attempts': 0,
                    'redaction_next_at': False,
                })
                rec._queue_provider_delete()
            else:
                rec._redaction_failed('A kept copy was not overwritten yet')

    @api.model
    def _cron_redact_recordings(self, limit=20):
        """Silence recordings that are pending or due for another try."""
        now = fields.Datetime.now()
        todo = self.search([
            ('redaction_state', 'in', ('pending', 'failed')),
            '|', ('redaction_next_at', '=', False), ('redaction_next_at', '<=', now),
        ], order='redaction_next_at, id', limit=limit)
        for rec in todo:
            try:
                with self.env.cr.savepoint():
                    rec._redact_stored_audio()
            except Exception as error:
                reason = redact_urls(str(error) or type(error).__name__)
                logger.warning('Silencing failed for %s %s: %s', self._name, rec.id, reason)
                try:
                    with self.env.cr.savepoint():
                        rec._redaction_failed('Silencing failed: {}'.format(reason))
                except Exception:
                    # A row that hit a write conflict cannot be written again in
                    # this transaction; the cron tries it again on its next run.
                    logger.warning(
                        'Could not record the silencing failure for %s %s', self._name, rec.id)
            if not self.env['ir.cron']._commit_progress(1):
                break

    def action_redact_now(self):
        if not self.env.user.has_group('connect.group_admin'):
            raise AccessError(_('Only Connect administrators can silence a recording now.'))
        self.sudo().filtered(
            lambda rec: rec.redaction_state in ('pending', 'failed')
        ).with_context(recording_redaction=True).write({
            'redaction_next_at': fields.Datetime.now()})
        self._trigger_redaction_cron()
        return True

    def _provider_delete_ready(self):
        return self.redaction_state in ('none', 'silenced')

    def write(self, vals):
        result = super().write(vals)
        if not self.env.context.get('recording_redaction'):
            watched = {'recording_attachment', 'media_url', 'start_time', 'duration', 'status'}
            if watched.intersection(vals):
                self._mark_redaction_pending()
        if {'recording_attachment', 'media_url', 'status'}.intersection(vals):
            self._queue_provider_delete()
        return result

    # Carrier copy. A recording is pulled into our archive, verified there, and
    # only then deleted at the carrier (connect.carrier.copy). The archive is
    # the Odoo attachment here; a storage module (connect_s3) answers for its
    # own backend through the _archive_* seams. A provider module answers for
    # its own carrier through _provider_owns_copy and _provider_delete_copy.

    def _queue_provider_delete(self):
        if not self or not self._provider_delete_enabled():
            return
        todo = self.filtered(
            lambda rec: not rec.provider_deleted_at
            and not rec.provider_delete_pending
            and rec.status == 'completed'
            and rec.sid
            and rec._provider_owns_copy()
            and rec._archive_queueable())
        if todo:
            todo.write({'provider_delete_pending': True, 'provider_delete_error': False})

    def _ingest_archive_copy(self):
        """Pull the carrier audio into the attachment when that is the archive.

        Returns True when it wrote the attachment. The write marks the
        recording pending, and the redaction cron silences the stored copy
        that is later verified.
        """
        self.ensure_one()
        if self._archive_mode() != 'attachment' or self._archive_available():
            return False
        content = self._download_recording_bytes()
        if not content:
            raise ValueError('The carrier returned an empty recording')
        extension = '.wav' if content.startswith(b'RIFF') else '.mp3'
        self.write({
            'recording_attachment': base64.b64encode(content),
            'recording_filename': self.recording_filename or '{}{}'.format(
                self.sid or self.id, extension),
        })
        return True

    def _stored_content_type(self, data):
        """The media type of the archived audio.

        The magic bytes of the audio decide first, since a carrier copy can be
        mp3 under a .wav key; then the file name; the attachment's own type
        answers last.
        """
        self.ensure_one()
        sniffed = sniffed_audio_type(data)
        if sniffed:
            return sniffed
        guessed = mimetypes.guess_type(self.recording_filename or '')[0]
        if guessed and guessed.startswith('audio/'):
            return guessed
        attachment = self.env['ir.attachment'].sudo().search([
            ('res_model', '=', self._name),
            ('res_field', '=', 'recording_attachment'),
            ('res_id', '=', self.id),
        ], limit=1)
        return audio_content_type(attachment.mimetype)

    @api.model
    def _cron_delete_provider_recordings(self, limit=PROVIDER_DELETE_BATCH):
        """Archive, verify, then delete queued recordings at their carrier."""
        self._run_carrier_cron(limit)

    @api.depends(
        'caller_user',
        'called_user',
        'call.caller_user',
        'call.called_users',
        'call.answered_user',
    )
    def _compute_users(self):
        for rec in self:
            users = rec.caller_user | rec.called_user
            if rec.call:
                users |= (
                    rec.call.caller_user
                    | rec.call.called_users
                    | rec.call.answered_user
                )
            rec.users = users

    def _fetch_media_to(self, temp_file):
        """Write this recording's audio into an open binary file object.

        Seam: storage add-ons (connect_twilio's S3 storage) override this to
        read the audio from their own backend instead of the provider's URL.
        """
        self.ensure_one()
        if self.recording_attachment:
            # Providers whose recording downloads require API auth
            # store the audio bytes on the record instead of
            # exposing a public media_url (e.g. connect_infobip,
            # Asterisk or LiveKit sidecars).
            temp_file.write(base64.b64decode(self.recording_attachment))
            return
        # Bounded download: media_url points at the provider's
        # recording store; without a timeout a hung endpoint
        # pins the worker.
        content, _content_type = fetch_trusted_media(
            self.env['connect.settings'].sudo(), self._get_media_download_url(),
            max_bytes=RECORDING_MAX_BYTES)
        temp_file.write(content)

    def _download_recording_audio(self):
        """Materialize the shared media seam for file-based consumers.

        The caller owns the returned file. Failed downloads leave no partial
        file behind. Storage overrides belong on _fetch_media_to so portal,
        synchronous transcription and chunked transcription read the same bytes.
        """
        self.ensure_one()
        suffix = os.path.splitext(self.recording_filename or '')[1] or '.wav'
        path = None
        try:
            with NamedTemporaryFile(delete=False, suffix=suffix) as media:
                path = media.name
                self._fetch_media_to(media)
            return path
        except Exception:
            if path and os.path.exists(path):
                os.unlink(path)
            raise

    def _download_recording_bytes(self):
        """The audio bytes the shared media seam yields, with no file left behind."""
        path = self._download_recording_audio()
        try:
            with open(path, 'rb') as media:
                return media.read()
        finally:
            os.unlink(path)

    def transcribe_recording(self, openai_api_key, summary_prompt):
        result = {}
        temp_file_path = None
        try:
            client = self.env['connect.settings'].get_openai_client()
            # OpenAI infers the audio container from the file extension, so
            # keep the original one when the filename is known.
            suffix = os.path.splitext(self.recording_filename or '')[1] or '.mp3'
            with NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
                self._fetch_media_to(temp_file)
                temp_file_path = temp_file.name
            with open(temp_file_path, 'rb') as audio_file:
                transcript = client.audio.transcriptions.create(
                    model=self._get_transcription_model(), file=audio_file,
                    response_format='verbose_json', timestamp_granularities=["segment"])
            result['transcription_price'] = self._get_transcription_price(transcript)
            segments = ''
            for s in transcript.segments:
                seconds = int(s.start)
                ts = f"{int(seconds // 3600):02d}:{int((seconds % 3600) // 60):02d}:{int(seconds % 60):02d}"
                segments += '{} {}\n'.format(ts, s.text)
            result['transcript'] = segments
            if self._is_summarizable(segments):
                result.update(self.make_summary(client, summary_prompt, segments))
            result.setdefault('transcription_error', False)
        except Exception as e:
            logger.exception(f'Transcribe error: {e}')
            result['transcription_error'] = redact_urls(str(e))[:200]
        finally:
            # NamedTemporaryFile(delete=False) is not auto-removed; drop the
            # downloaded audio so /tmp does not grow without bound.
            if temp_file_path and os.path.exists(temp_file_path):
                try:
                    os.unlink(temp_file_path)
                except OSError:
                    logger.warning('Could not remove temp file %s', temp_file_path)
            result['transcription_pending'] = False
            self.write(result)
            self._delete_after_successful_transcription()

    @api.model
    def _format_transcription_price(self, price):
        if price is None or price is False:
            return False
        try:
            value = Decimal(str(price)).quantize(
                self._TRANSCRIPTION_PRICE_QUANTUM,
                rounding=ROUND_HALF_UP,
            )
        except (InvalidOperation, TypeError, ValueError):
            logger.warning('Invalid transcription price: %r', price)
            return False
        return format(value, 'f').rstrip('0').rstrip('.') or '0'

    @api.model
    def _get_transcription_price(self, transcript):
        usage = getattr(transcript, 'usage', None)
        duration = getattr(usage, 'seconds', None)
        if not isinstance(duration, (int, float, Decimal)):
            duration = getattr(transcript, 'duration', None)
        if not isinstance(duration, (int, float, Decimal)):
            logger.warning('OpenAI transcription response has no duration')
            return False
        price = (
            Decimal(str(duration))
            * self._TRANSCRIPTION_PRICE_PER_MINUTE
            / Decimal('60')
        )
        return self._format_transcription_price(price)

    def _get_transcription_model(self):
        """Transcription model name; an extension may return its configured one."""
        return self._TRANSCRIPTION_MODEL

    def _get_completion_model(self):
        """Summary model name; an extension may return its configured one."""
        return (
            os.environ.get('OPENAI_COMPLETION_MODEL')
            or self.env['connect.settings'].get_param(
                'openai_summary_model', 'gpt-5.4-mini')
        )

    def make_summary(self, client, summary_prompt, transcript):
        logger.info('Make summary!')
        try:
            model = self._get_completion_model()
            max_tokens = int(os.environ.get('OPENAI_COMPLETION_MAX_TOKENS', 4096))
            completion_params = {
                'model': model,
                'messages': [
                    {
                        'role': 'user',
                        'content': summary_prompt
                    },
                    {
                        'role': 'user',
                        'content': transcript,
                    },
                ],
            }
            if model.startswith('gpt-5'):
                completion_params['max_completion_tokens'] = max_tokens
            else:
                completion_params.update({
                    'temperature': float(os.environ.get(
                        'OPENAI_COMPLETION_TEMPERATURE', 0.5)),
                    'max_tokens': max_tokens,
                    'top_p': float(os.environ.get('OPENAI_COMPLETION_TOP_P', 1.0)),
                    'frequency_penalty': float(os.environ.get(
                        'OPENAI_COMPLETION_FREQUENCY_PENALTY', 0.0)),
                    'presence_penalty': float(os.environ.get(
                        'OPENAI_COMPLETION_PRESENCE_PENALTY',
                        os.environ.get('OPENAI_COMPLETION_PRESENSE_PENALTY', 0.0))),
                })
            response = client.chat.completions.create(**completion_params)
            logger.info('%s', response.usage)
            return {'summary': response.choices[0].message.content.strip('\n\n')}
        except Exception as e:
            logger.exception(f'Summary error: {e}')
            return {'transcription_error': redact_urls(str(e))[:200]}

    @api.model
    def _is_summarizable(self, transcript):
        """True when the transcript has enough words to summarize."""
        words = re.findall(r'\w+', TIMESTAMP_RE.sub(' ', transcript or ''))
        return len(words) >= MIN_SUMMARY_WORDS

    def get_transcript(self, fail_silently=False):
        self.ensure_one()
        openai_key = self.env['connect.settings'].sudo().get_param('openai_api_key')
        if not openai_key:
            if fail_silently:
                logger.warning('OpenAI key is not set! Transcription will not be available.')
                return False
            else:
                raise ValidationError(_('OpenAI key is not set!'))
        summary_prompt = self.env['connect.settings'].get_param('summary_prompt')
        if not self.media_url and not self.recording_attachment:
            raise ValidationError(_('Recording is not available yet!'))
        self.transcribe_recording(openai_key, summary_prompt)

    @api.private
    def update_transcript(self, data):
        self.ensure_one()
        call = self.call
        vals = {
            'transcript': data.get('transcript'),
            'transcription_price': self._format_transcription_price(
                data.get('transcription_price')
            ),
            'summary': (
                data.get('summary')
                if self._is_summarizable(data.get('transcript')) else False),
            'transcription_token': False,
            'transcription_error': data.get('transcription_error'),
            'transcription_pending': False,
        }
        self.with_context(tracking_disable=True).write(vals)
        self._delete_after_successful_transcription()
        if call:
            self.env['connect.settings'].connect_reload_view('connect.call')
        self.env['connect.settings'].connect_reload_view('connect.recording')
        if data.get('notify_uid'):
            self.env['connect.settings'].connect_notify(
                'Transcript updated', notify_uid=data['notify_uid'])

    def _delete_after_successful_transcription(self):
        """Remove processed audio only after its analysis is durable."""
        self.ensure_one()
        if (
            not self.exists()
            or not self.call
            or not self.transcript
            or self.transcription_error
        ):
            return False
        delete_recording = self.env['connect.settings'].sudo().get_param(
            'delete_recording_after_transcription'
        )
        if not delete_recording:
            return False
        self.unlink()
        return True

    def _get_recording_widget(self):
        proxy_recordings = self.env['connect.settings'].sudo().get_param('proxy_recordings')
        for rec in self:
            media_url = rec._get_media_src(proxy_recordings)
            if media_url:
                rec.recording_widget = audio_player(media_url)
            else:
                rec.recording_widget = rec._unavailable_note()

    def _unavailable_note(self):
        """The line shown where a recording has no playable source.

        Empty when the recording never had audio.
        """
        self.ensure_one()
        if self.provider_delete_error:
            return placeholder(
                _('Recording unavailable: %s', self.provider_delete_error), 'danger')
        if self.provider_delete_pending:
            return placeholder(_('Recording is being archived'))
        return ''

    def _get_media_src(self, proxy_recordings):
        """Return the URL the player should point at, '' when there is none.

        Seam: storage add-ons (connect_twilio's S3 storage) override this to
        hand out a backend-specific URL, e.g. an S3 presigned URL.
        """
        self.ensure_one()
        if self.recording_attachment:
            return self.get_attachment_media_url()
        if self.media_url:
            if proxy_recordings:
                return '/connect/recording/{}'.format(self.id)
            return self.media_url
        return ''

    def _get_media_download_url(self):
        """Return the provider URL to download this recording from now.

        Called only when the audio is actually fetched (proxy playback and
        transcription), never while rendering a list or form, so a provider
        override may call its API here. Seam: providers whose stored link is
        short-lived (connect_telnyx: 10-minute signed URLs) override this to
        request a fresh link.
        """
        self.ensure_one()
        return self.media_url

    def get_attachment_media_url(self):
        self.ensure_one()
        if not self.recording_attachment:
            return ''
        return '/connect/recording/{}'.format(self.id)

    def _get_list_view_summary(self):
        for rec in self:
            rec.list_view_summary = rec.summary

    def unlink(self):
        self._sync_analysis_to_call()
        return super().unlink()

    @api.model_create_multi
    def create(self, vals_list):
        if self.env.context.get('skip_transcription'):
            recs = super().create(vals_list)
        else:
            transcript_calls = self.env['connect.settings'].sudo().get_param('transcript_calls')
            recs = super(Recording, self.with_context(
                mail_create_nosubscribe=True, mail_create_nolog=True)).create(vals_list)
            if transcript_calls:
                # Defer transcription to _cron_transcribe_recordings. Running
                # the Whisper + GPT round trip inline blocked the provider
                # webhook that created the recording (timeout -> retry ->
                # duplicate processing) and was only survivable via a
                # mid-create cr.commit() that broke the caller transaction's
                # atomicity. The flag is the cron's work queue instead.
                recs.filtered(lambda r: not r.transcript).transcription_pending = True
        recs._mark_redaction_pending()
        recs._queue_provider_delete()
        return recs

    @api.model
    def _cron_transcribe_recordings(self, limit=20):
        """Transcribe recordings queued by create() (transcription_pending).

        Runs out of the request path so a slow OpenAI round trip never
        blocks a provider webhook. Each recording is committed
        independently so one failure does not roll back the batch.
        """
        pending = self.search([('transcription_pending', '=', True)], limit=limit)
        for rec in pending:
            try:
                if not rec.transcript:
                    rec.get_transcript(fail_silently=True)
            except Exception:
                logger.exception('Cron transcript error for recording %s', rec.id)
            # Clear the flag whether or not it succeeded: transcribe_recording
            # records the transcript or the error, and a single attempt
            # matches the previous inline behaviour while avoiding an
            # unbounded retry loop. The commit is safe here — the cron owns
            # its own transaction, unlike create().
            if rec.exists():
                rec.transcription_pending = False
            self.env.cr.commit()

    @api.depends('duration')
    def _get_duration_human(self):
        for record in self:
            if record.duration is not None:
                minutes = record.duration // 60
                seconds = record.duration % 60
                record.duration_human = '{:02}:{:02}'.format(minutes, seconds)
            else:
                record.duration_human = "00:00"

    @api.constrains('call', 'transcript', 'summary')
    def _sync_analysis_to_call(self):
        for rec in self.filtered('call'):
            recordings = self.search(
                [('call', '=', rec.call.id)], order='id desc'
            )
            vals = {}
            latest_transcript = recordings.filtered('transcript')[:1]
            latest_summary = recordings.filtered('summary')[:1]
            if rec == latest_transcript:
                vals['transcript'] = rec.transcript
            if rec == latest_summary:
                vals['summary'] = rec.summary
            if vals:
                rec.call.with_user(SUPERUSER_ID).write(vals)
