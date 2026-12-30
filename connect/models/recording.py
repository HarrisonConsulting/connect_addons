import base64
import io
import json
import logging
import math
import mimetypes
import os
import re
import traceback
import wave
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from tempfile import NamedTemporaryFile

import httpx
import openai
import requests

from odoo import _, fields, models, api, SUPERUSER_ID
from odoo.exceptions import AccessError, UserError, ValidationError

from ..compat import binary_content
from ..tools.concurrency import is_concurrency_error, reraise_if_concurrency_retry
from ..tools.cron import wake_cron
from ..tools.job import in_job, job_transaction, run_item, write_result
from .card_guard import (DATA_REMOVED, PAD_AFTER_MS, PAD_BEFORE_MS, WITHHELD, Token,
                         mask_chunks, mask_html, mask_text, merge_intervals, merge_spans, place, scan)
from .carrier_copy import PROVIDER_DELETE_BATCH, redact_urls, verify_attachment
from .media_fetch import (RECORDING_MAX_BYTES, MediaGoneError, TransientMediaError, audio_content_type, fetch_trusted_media,
                          sniffed_audio_type)
from .media_html import audio_player, placeholder

logger = logging.getLogger(__name__)

# A transcript with fewer words than this is not worth summarizing: the model
# only answers "the transcript is too short to summarize", which then lands in
# every linked chatter as noise.
MIN_SUMMARY_WORDS = 8
# A name in single or double braces inside a summary prompt, such as {caller_name}.
SUMMARY_PLACEHOLDER_RE = re.compile(r'(\{)?\{\s*(?P<name>[A-Za-z_][\w.]*)\s*\}(?(1)\})')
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

# Wait before an automatic transcription is tried again after a transient
# failure, by failed attempts so far. The last step repeats.
TRANSCRIPTION_BACKOFF = (60, 300, 900, 3600)
MAX_TRANSCRIPTION_ATTEMPTS = 8
# How long a recording with no call yet waits for the callback that links it.
SETTLE_WAIT = timedelta(seconds=30)

FETCH_FAILED_NOTE = 'Could not fetch audio to redact: {}'
UNPLACED_NOTE = 'card data found in text but not placed in audio'
# A recording whose card check failed is tried again no sooner than this.
CARD_RETRY_WAIT = timedelta(hours=1)
# Failed card checks after which a recording is left for a person.
MAX_CARD_ATTEMPTS = 5
# Every stored field that holds speech text.
CARD_TEXT_FIELDS = (
    'transcript', 'summary', 'voicemail_transcript',
    'elevenlabs_transcript', 'elevenlabs_summary')
TONE_HZ = 1000
TONE_DBFS = -20
REASON_WORDS = {
    'pause': 'pause or stop', 'pan': 'card number', 'pan_partial': 'card number',
    'cvc': 'security code', 'expiry': 'expiry date',
}


def _tone_frames(params):
    """One repeating period of the replacement tone, as frames."""
    width, rate = params.sampwidth, params.framerate or 1
    period = rate // math.gcd(rate, TONE_HZ)
    amplitude = (2 ** (8 * width - 1) - 1) * 10 ** (TONE_DBFS / 20.0)
    frames = bytearray()
    for index in range(period):
        value = int(round(amplitude * math.sin(2 * math.pi * TONE_HZ * index / rate)))
        # 8 bit wav samples are unsigned around 128; wider ones are signed.
        sample = bytes([value + 128]) if width == 1 else value.to_bytes(width, 'little', signed=True)
        frames += sample * params.nchannels
    return bytes(frames)


def silence_wav_spans(wav_bytes, spans, fill='silence'):
    """Replace the samples that fall inside ``spans``.

    Each span is ``(start_ms, end_ms)``. ``end_ms`` of None runs to the end
    of the file. ``fill`` is silence or tone. A tone sample depends only on its
    position in the file, so filling twice writes the same bytes. The result is
    a wav with the same parameters.
    """
    source = io.BytesIO(wav_bytes)
    with wave.open(source, 'rb') as reader:
        params = reader.getparams()
        frames = bytearray(reader.readframes(reader.getnframes()))
    width = params.sampwidth * params.nchannels
    rate = params.framerate or 1
    total = len(frames)
    tone = _tone_frames(params) if fill == 'tone' else None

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
        if tone:
            offset = start % len(tone)
            repeats = (offset + end - start) // len(tone) + 1
            frames[start:end] = (tone * repeats)[offset:offset + end - start]
        else:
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
    _carrier_cron = 'connect.cron_delete_provider_recordings'
    _order = 'id desc'

    _TRANSCRIPTION_MODEL = 'whisper-1'
    _TRANSCRIPTION_PRICE_PER_MINUTE = Decimal('0.006')
    _TRANSCRIPTION_PRICE_QUANTUM = Decimal('0.000001')

    call = fields.Many2one('connect.call', ondelete='set null', help='Call this recording belongs to.')
    channel = fields.Many2one('connect.channel', ondelete='set null',
        help='Call leg this recording belongs to.')
    company_id = fields.Many2one(
        'res.company', compute='_compute_recording_company', store=True, index=True, compute_sudo=True,
        help="Company the recording belongs to: its call's, else its leg's, else the "
             "contact's, else the called user's.")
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
    price = fields.Char(groups='connect.group_admin,connect.group_webhook',
        help='Cost the carrier reported for the recording.')
    price_unit = fields.Char(groups='connect.group_admin,connect.group_webhook',
        help='Currency of the recording cost.')
    source = fields.Char(help='What started the recording, as the carrier reports it.')
    duration = fields.Integer(help='Length of the recording in seconds.')
    duration_human = fields.Char(compute='_get_duration_human',
        help='Length of the recording, written as minutes and seconds.')
    start_time = fields.Datetime(help='When the recording started.')
    status = fields.Char(help='Recording status the carrier reported.')
    recording_widget = fields.Html(compute='_get_recording_widget', string='Recording', sanitize=False,
        help='Player for the recording.')
    transcript = fields.Text(help='Text transcript of the recording.')
    transcription_attempts = fields.Integer(
        readonly=True, copy=False,
        help='Automatic transcription attempts that met a transient service failure.')
    transcription_retry_at = fields.Datetime(
        readonly=True, copy=False, help='When automatic transcription is tried again.')
    audio_available = fields.Boolean(
        compute='_compute_audio_available',
        help='The audio can be read, from our archive or from the carrier.')
    transcription_token = fields.Char(
        groups='connect.group_admin,connect.group_webhook', copy=False,
        help='One-time token that matches the transcription callback to this recording.')
    transcription_error = fields.Char(
        string='Transcript failed',
        help='Why this recording could not be transcribed.',
    )
    # Work-queue flag for automatic transcription or summary-only processing.
    transcription_pending = fields.Boolean(default=False, copy=False,
        help='Set while a transcription has been requested and not yet returned.')
    transcription_requested = fields.Boolean(
        string='Transcription Requested', readonly=True, copy=False,
        help='A person asked for this transcript, so the job writes it whatever the automatic rules say.')
    unstored_transcription = fields.Binary(
        attachment=True, copy=False, groups='base.group_system',
        help='A finished transcription, card data already masked, that concurrent writes kept out of '
             'this recording. The transcription job stores it on its next run.')
    transcription_price = fields.Char(groups='connect.group_admin,connect.group_webhook',
        help='Cost the provider reported for the transcription.')
    summary = fields.Html(help='Summary of the recorded conversation.')
    card_scan_state = fields.Selection(
        [
            ('not_scanned', 'Not scanned'),
            ('clean', 'No card data found'),
            ('found', 'Card data found'),
            ('unplaced', 'Card data not placed in audio'),
            ('error', 'Card check did not finish'),
        ],
        default='not_scanned', index=True, readonly=True, copy=False,
        help='Whether this recording was checked for card data, and the result.')
    card_scanned_at = fields.Datetime(
        readonly=True, copy=False, help='When the last card data check ran.')
    card_detector_version = fields.Char(
        readonly=True, copy=False,
        help='Version of the card data detector that checked this recording.')
    card_check_attempts = fields.Integer(
        readonly=True, copy=False,
        help='Card checks that failed since the last one that finished. '
             'After five the recording is no longer retried.')
    card_span_ids = fields.One2many(
        'connect.recording.span', 'recording', string='Card data stretches', readonly=True,
        help='Where card data sits in the audio. No digits are kept.')
    list_view_summary = fields.Html(compute='_get_list_view_summary',
        help='Short summary shown in the recordings list.')
    can_save_copy = fields.Boolean(
        compute='_compute_can_save_copy', groups='connect.group_admin',
        help='Whether the audio is only at the carrier and can be copied into our storage.')
    redaction_note = fields.Char(
        help='What the last silencing attempt did, or why it could not finish. '
             'Display text; the state is redaction_state.',
    )
    redaction_state = fields.Selection(
        [
            ('none', 'Nothing to silence'),
            ('pending', 'Not yet silenced'),
            ('silenced', 'Silenced'),
            ('failed', 'Silencing failed, retrying'),
        ],
        default='none', index=True, readonly=True, copy=False, tracking=True,
        help='none: no stretch to silence. pending: pause, stop or card data stretches '
             'the kept copies do not yet silence; audio is archived and served meanwhile. '
             'silenced: every audio copy we keep is silenced to the current stretches; '
             'a storage bucket that keeps object versions still holds the earlier one. '
             'failed: the last attempt failed, or card data could not be placed in the '
             'audio; it retries on a backoff and audio is archived and served meanwhile.',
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
        """Pause and stop stretches and detected card data, merged."""
        self.ensure_one()
        detected = [
            (span.start_ms, span.end_ms)
            for span in self.sudo().card_span_ids if span.reason != 'unplaced']
        return merge_intervals(self._mark_spans() + detected)

    def _has_unplaced_card_data(self):
        self.ensure_one()
        return any(span.reason == 'unplaced' for span in self.sudo().card_span_ids)

    def _redaction_summary(self, spans):
        """What a silencing pass covers, in words."""
        reasons = ['pause'] if self._mark_spans() else []
        reasons += self.sudo().card_span_ids.filtered(
            lambda span: span.reason != 'unplaced').mapped('reason')
        words = list(dict.fromkeys(REASON_WORDS[reason] for reason in reasons))
        note = 'Silenced {} {}'.format(len(spans), 'stretch' if len(spans) == 1 else 'stretches')
        return '{}: {}.'.format(note, ', '.join(words)) if words else note + '.'

    def _mark_spans(self):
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

    @api.depends('media_url', 'recording_attachment')
    def _compute_audio_available(self):
        for rec in self:
            rec.audio_available = bool(rec.media_url or rec._archive_available())

    @api.model
    def _is_transient_error(self, error):
        """True for a failure that a later attempt may not meet: a connection
        error, a timeout or an HTTP 5xx answer. Storage add-ons add their own."""
        if isinstance(error, (TransientMediaError, openai.APIConnectionError, httpx.TransportError,
                              requests.ConnectionError, requests.Timeout)):
            return True
        status = getattr(error, 'status_code', None) or getattr(
            getattr(error, 'response', None), 'status_code', None)
        return isinstance(status, int) and status >= 500

    @api.model
    def _transcription_retry_delay(self, attempts):
        """Seconds to wait after the given number of earlier failed attempts."""
        return TRANSCRIPTION_BACKOFF[min(attempts, len(TRANSCRIPTION_BACKOFF) - 1)]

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
        """Flag recordings with stretches to silence and wake the redaction cron.

        A recording with stretches that is not already pending
        becomes pending. One left with no stretch drops back to none. Nothing
        here reads audio, so a request that rewrites a recording stays fast.
        """
        now = fields.Datetime.now()
        due, again = self.browse(), self.browse()
        for rec in self:
            if rec._audio_gone():
                if rec.redaction_state in ('pending', 'failed'):
                    rec.with_context(recording_redaction=True).write({
                        'redaction_state': 'none', 'redaction_next_at': False})
                continue
            has_spans = bool(rec._redaction_spans())
            if not has_spans and rec._has_unplaced_card_data():
                if rec.redaction_state != 'failed':
                    rec._redaction_failed(UNPLACED_NOTE)
                continue
            if has_spans and rec.redaction_state != 'pending':
                due |= rec
            elif has_spans:
                again |= rec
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
        if again:
            # A job that is silencing this recording must meet the new stretch.
            again.with_context(recording_redaction=True).write({'redaction_next_at': now})
        if due or again:
            wake_cron(self.env, 'connect.cron_redact_recordings')

    def _redaction_copies_current(self):
        """True when every copy we keep carries the silenced bytes.

        A storage module that keeps its own copy answers for it.
        """
        self.ensure_one()
        return True

    def _redaction_failed(self, note):
        """Record a failed attempt, and when the cron may try again."""
        self.ensure_one()
        if self._audio_gone():
            self._mark_redaction_pending()
            return
        attempts = self.redaction_attempts + 1
        step = REDACTION_BACKOFF[min(attempts - 1, len(REDACTION_BACKOFF) - 1)]
        next_at = fields.Datetime.now() + step
        self.with_context(recording_redaction=True).write({
            'redaction_state': 'failed',
            'redaction_note': note[:200],
            'redaction_attempts': attempts,
            'redaction_next_at': next_at,
        })
        wake_cron(self.env, 'connect.cron_redact_recordings', next_at)

    def _redact_stored_audio(self):
        """Silence pause, stop and card data spans on the copy we keep.

        Provider pause is attempted separately. This is what makes the copy
        match the marks when the provider kept recording. It records its
        outcome in redaction_state and never raises for a bad or missing copy.
        """
        fill = self.env['connect.settings'].sudo().get_param('redaction_fill') or 'tone'
        for rec in self:
            spans = rec._redaction_spans()
            if not spans:
                write_result(self.env, rec._nothing_to_silence)
                continue
            address = rec.media_url
            try:
                redacted, note = rec._silenced_audio(spans, fill)
            except MediaGoneError as error:
                if rec._removed_at_carrier():
                    write_result(self.env, rec._note_removed_at_carrier)
                    continue
                redacted, note = None, FETCH_FAILED_NOTE.format(error)
            if not redacted:
                write_result(self.env, lambda: rec._redaction_failed(note))
                continue
            if write_result(self.env, lambda: rec._store_silenced_audio(redacted, note, address)):
                rec._refresh_kept_copies()
                write_result(self.env, lambda: rec._audio_silenced(spans))

    def _store_silenced_audio(self, redacted, note, address):
        """Returns False when the audio went away while it was silenced."""
        if not self.exists():
            return False
        if not (self.recording_attachment or self._takes_audio()):
            self._redaction_failed('The audio was withheld while it was silenced')
            return False
        self.with_context(recording_redaction=True).write({
            'recording_attachment': base64.b64encode(redacted),
            'redaction_note': note[:200],
        })
        self._audio_copied(address)
        return True

    def _silence_again(self):
        self.with_context(recording_redaction=True).write({
            'redaction_state': 'pending', 'redaction_next_at': fields.Datetime.now()})
        wake_cron(self.env, 'connect.cron_redact_recordings')

    def _nothing_to_silence(self):
        if self._redaction_spans():
            # A stretch arrived since the spans were read.
            self._silence_again()
        elif self._has_unplaced_card_data():
            self._redaction_failed(UNPLACED_NOTE)
        elif self.redaction_state != 'none':
            self.with_context(recording_redaction=True).write({
                'redaction_state': 'none', 'redaction_next_at': False})
            self._queue_provider_delete()

    def _silenced_audio(self, spans, fill):
        """``(wav bytes with the spans silenced, what was silenced)``, or ``(None, why not)``."""
        if not (self.media_url or self._archive_available()):
            return None, 'No audio to silence yet'
        try:
            payload = self._read_audio_bytes()
        except MediaGoneError:
            raise
        except Exception as error:
            return None, FETCH_FAILED_NOTE.format(redact_urls(str(error)))
        if not payload:
            return None, 'No audio to silence yet'
        if not payload.startswith(b'RIFF'):
            return None, 'Audio is not wav; marks are kept for a later redact.'
        try:
            return silence_wav_spans(payload, spans, fill=fill), self._redaction_summary(spans)
        except (wave.Error, EOFError) as error:
            return None, 'Could not read wav: {}'.format(error)

    def _refresh_kept_copies(self):
        """Bring a copy that a storage module keeps up to the attachment's bytes."""

    def _audio_silenced(self, spans):
        """Record the outcome once the attachment holds silence over SPANS."""
        rec = self.with_context(recording_redaction=True)
        if self._redaction_spans() != spans:
            # A stretch that arrived during the work is not silenced yet.
            self._silence_again()
        elif self._has_unplaced_card_data():
            self._redaction_failed(UNPLACED_NOTE)
        elif self._redaction_copies_current():
            rec.write({
                'redaction_state': 'silenced',
                'redaction_silenced_at': fields.Datetime.now(),
                'redaction_attempts': 0,
                'redaction_next_at': False,
            })
            self._queue_provider_delete()
        else:
            self._redaction_failed('A kept copy was not overwritten yet')

    @api.model
    def _cron_redact_recordings(self, limit=20):
        """Silence recordings that are pending or due for another try."""
        now = fields.Datetime.now()
        todo = self.search([
            ('redaction_state', 'in', ('pending', 'failed')),
            '|', ('redaction_next_at', '=', False), ('redaction_next_at', '<=', now),
        ], order='redaction_next_at, id', limit=limit)
        out_of_time = False
        with job_transaction(self.env):
            for rec in todo:
                run_item(self.env, rec._redact_stored_audio, rec._silencing_raised)
                if not self.env['ir.cron']._commit_progress(1):
                    out_of_time = True
                    break
        if out_of_time or len(todo) == limit:
            wake_cron(self.env, 'connect.cron_redact_recordings',
                      fields.Datetime.now() + timedelta(minutes=1))
        if any(todo.exists().mapped('transcription_pending')):
            wake_cron(self.env, 'connect.cron_transcribe_recordings')

    def _silencing_raised(self, error):
        reason = redact_urls(str(error) or type(error).__name__)
        logger.warning('Silencing failed for %s %s: %s', self._name, self.id, reason)
        if self.exists():
            self._redaction_failed('Silencing failed: {}'.format(reason))

    def action_redact_now(self):
        if not self.env.user.has_group('connect.group_admin'):
            raise AccessError(_('Only Connect administrators can silence a recording now.'))
        self.sudo().filtered(
            lambda rec: rec.redaction_state in ('pending', 'failed')
        ).with_context(recording_redaction=True).write({
            'redaction_next_at': fields.Datetime.now()})
        wake_cron(self.env, 'connect.cron_redact_recordings')
        return True

    def action_clear_unplaced_card_data(self):
        """A person has dealt with card data that no stretch of audio covers."""
        if not self.env.user.has_group('connect.group_admin'):
            raise AccessError(_('Only Connect administrators can dismiss card data.'))
        for rec in self.sudo():
            unplaced = rec.card_span_ids.filtered(lambda span: span.reason == 'unplaced')
            if not unplaced:
                continue
            unplaced.unlink()
            rec.write(rec._checked_values('found'))
            rec._message_log(body=_(
                'Card data that could not be placed in the audio was dismissed.'))
            rec._mark_redaction_pending()
        return True

    def _provider_delete_ready(self):
        return self.redaction_state in ('none', 'silenced')

    def write(self, vals):
        vals, hits = self._mask_card_fields(vals, 'connect.recording write')
        vals = self._queue_withheld(vals)
        if 'transcription_pending' in vals and not vals['transcription_pending']:
            # What leaves the queue has been answered, whoever asked for it.
            vals = dict(vals, transcription_requested=False)
        result = super().write(vals)
        if hits:
            self._record_backstop_hits(hits)
        if not self.env.context.get('recording_redaction'):
            watched = {'recording_attachment', 'media_url', 'start_time', 'duration', 'status'}
            if watched.intersection(vals):
                self._mark_redaction_pending()
        if {'recording_attachment', 'media_url', 'status'}.intersection(vals):
            self._queue_provider_delete()
        if vals.get('transcription_pending') or vals.get('call'):
            self.filtered('transcription_pending')._wake_transcription()
        return result

    def _settled_at(self):
        """When background work on these may start: None for now, once a call is known."""
        if not self or any(rec.call for rec in self):
            return None
        return fields.Datetime.now() + SETTLE_WAIT

    def _wake_transcription(self):
        now = fields.Datetime.now()
        due = self.filtered(
            lambda rec: not rec.transcription_retry_at or rec.transcription_retry_at <= now)
        if due:
            wake_cron(self.env, 'connect.cron_transcribe_recordings', due._settled_at())
        if self - due:
            wake_cron(self.env, 'connect.cron_transcribe_recordings',
                      min((self - due).mapped('transcription_retry_at')))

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
            todo._enqueue_carrier_copy()

    def _ingest_archive_copy(self):
        """Pull the carrier audio into the attachment when that is the archive.

        Returns True when it wrote the attachment. The write marks the
        recording pending, and the redaction cron silences the stored copy
        that is later verified.
        """
        self.ensure_one()
        if self._archive_mode() != 'attachment' or self._archive_available():
            return False
        address = self.media_url
        content = self._download_recording_bytes()
        if not content:
            raise ValueError('The carrier returned an empty recording')
        extension = '.wav' if content.startswith(b'RIFF') else '.mp3'

        def store():
            if not self.exists() or self._archive_available() or not self._takes_audio():
                return False
            self.write({
                'recording_attachment': base64.b64encode(content),
                'recording_filename': self.recording_filename or '{}{}'.format(
                    self.sid or self.id, extension),
            })
            self._audio_copied(address)
            return True

        return write_result(self.env, store)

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

    @api.depends('call.company_id', 'channel.company_id', 'partner.company_id', 'called_user')
    def _compute_recording_company(self):
        for rec in self:
            rec.company_id = (rec.call.company_id or rec.channel.company_id
                              or rec.partner.company_id or rec.called_user.company_id)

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
            temp_file.write(binary_content(self.recording_attachment))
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

    # Card data. Text is masked before it is stored or sent to the summary
    # model; the matching audio is silenced by the redaction pipeline.

    @api.model
    def _card_guard_enabled(self):
        return bool(self.env['connect.settings'].sudo().get_param('card_guard'))

    @api.model
    def _card_scan_only(self):
        """True when audio is transcribed only to look for card data."""
        settings = self.env['connect.settings'].sudo()
        return bool(
            self._card_guard_enabled()
            and settings.get_param('card_guard_scan_all')
            and not settings.get_param('transcript_calls'))

    @api.model
    def _transcription_granularities(self):
        """Timestamps to ask for; override for a model without word times."""
        return ['word', 'segment']

    def _request_transcription(self, client):
        """The provider's verbose response for this recording's audio."""
        # OpenAI infers the audio container from the file extension, so
        # keep the original one when the filename is known.
        suffix = os.path.splitext(self.recording_filename or '')[1] or '.mp3'
        temp_file_path = None
        try:
            with NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
                temp_file_path = temp_file.name
                self._fetch_media_to(temp_file)
            granularities = self._transcription_granularities()
            with open(temp_file_path, 'rb') as audio_file:
                request = dict(
                    model=self._get_transcription_model(), file=audio_file,
                    response_format='verbose_json')
                try:
                    return client.audio.transcriptions.create(
                        timestamp_granularities=granularities, **request)
                except Exception as error:
                    if 'granularit' not in str(error).lower() or granularities == ['segment']:
                        raise
                    audio_file.seek(0)
                    return client.audio.transcriptions.create(
                        timestamp_granularities=['segment'], **request)
        finally:
            # NamedTemporaryFile(delete=False) is not auto-removed; drop the
            # downloaded audio so /tmp does not grow without bound.
            if temp_file_path and os.path.exists(temp_file_path):
                try:
                    os.unlink(temp_file_path)
                except OSError:
                    logger.warning('Could not remove temp file %s', temp_file_path)

    def _read_transcription(self, response):
        """Words, segments and length of a response, in milliseconds."""

        def read(item, name):
            return item.get(name) if isinstance(item, dict) else getattr(item, name, None)

        def ms(value):
            if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
                return int(value * 1000)
            return None

        words = [
            Token(str(read(word, 'word')).strip(), ms(read(word, 'start')), ms(read(word, 'end')))
            for word in (read(response, 'words') or [])]
        segments = [
            Token(str(read(segment, 'text') or '').strip(),
                  ms(read(segment, 'start')), ms(read(segment, 'end')))
            for segment in (read(response, 'segments') or [])]
        text = read(response, 'text')
        if not segments and isinstance(text, str) and text.strip():
            segments = [Token(text.strip())]
        return words, segments, ms(read(response, 'duration'))

    def _drop_marked_words(self, words, segments):
        """Leave out what was said inside pause and stop stretches."""
        marked = self._mark_spans()
        if not marked:
            return words, segments

        def inside(token):
            if token.start_ms is None:
                return False
            end = token.end_ms if token.end_ms is not None else token.start_ms
            return any(
                end > start and (stop is None or token.start_ms < stop)
                for start, stop in marked)

        kept = [word for word in words if not inside(word)]
        rebuilt = []
        for segment in segments:
            if not inside(segment):
                rebuilt.append(segment)
                continue
            upper = segment.end_ms if segment.end_ms is not None else float('inf')
            # Without word times the whole segment goes: part of it is marked.
            text = ' '.join(
                word.text for word in kept
                if word.start_ms is not None and segment.start_ms <= word.start_ms < upper)
            rebuilt.append(Token(text, segment.start_ms, segment.end_ms))
        return kept, rebuilt

    def _guard_transcript(self, response):
        """``(transcript lines, card span values)`` with no card data in the text."""
        words, segments, duration_ms = self._read_transcription(response)
        words, segments = self._drop_marked_words(words, segments)
        texts = [segment.text for segment in segments]
        rows = []
        if self._card_guard_enabled():
            extra = self.env['connect.card.detector']._extra_detectors()
            word_hits = scan(words)
            if extra:
                word_hits += [
                    replace(hit, learned=True)
                    for hit in scan(words, extra) if hit not in word_hits]
            placed = []
            for hit in word_hits:
                start, end = words[hit.first].start_ms, words[hit.last].end_ms
                if start is not None and end is not None:
                    placed.append(dict(place(
                        start, end, hit.kind, hit.confidence, 'word', duration_ms),
                        learned=hit.learned))
            texts, text_hits = mask_chunks(texts, extra)
            unplaced = set()
            for hit in text_hits:
                start = segments[hit.first_chunk].start_ms
                end = segments[hit.last_chunk].end_ms
                if start is None or end is None:
                    unplaced.add(hit.kind)
                    continue
                # A learned word span never stands in for a rule finding.
                if not any(span['reason'] == hit.kind and span['placed_by'] == 'word'
                           and (hit.learned or not span.get('learned'))
                           and span['start_ms'] < end and span['end_ms'] > start
                           for span in placed):
                    placed.append(place(
                        start, end, hit.kind, hit.confidence, 'segment', duration_ms))
            # A finding in the words that the text scan does not share leaves
            # the digits in that segment's text, so the text goes.
            for span in placed:
                if span['placed_by'] != 'word':
                    continue
                for number, segment in enumerate(segments):
                    if (segment.start_ms is None or segment.end_ms is None
                            or segment.end_ms <= span['start_ms'] + PAD_BEFORE_MS
                            or segment.start_ms >= span['end_ms'] - PAD_AFTER_MS):
                        continue
                    if not any(
                            (span.get('learned') or not hit.learned)
                            and hit.kind[:3] == span['reason'][:3]
                            and hit.first_chunk <= number <= hit.last_chunk
                            for hit in text_hits):
                        texts[number] = DATA_REMOVED
            rows = merge_spans(placed)
            rows += [{'reason': 'unplaced', 'placed_by': 'none', 'confidence': 'low'}
                     for _kind in sorted(unplaced)[:1]]
        lines = ''
        for segment, text in zip(segments, texts):
            if not text:
                continue
            seconds = (segment.start_ms or 0) // 1000
            lines += '{:02d}:{:02d}:{:02d} {}\n'.format(
                seconds // 3600, (seconds % 3600) // 60, seconds % 60, text)
        return lines, rows

    def _store_card_spans(self, rows, origin='detected'):
        """Add the spans not already held and return the resulting scan state."""
        self.ensure_one()
        held = {
            (span.reason, span.start_ms, span.end_ms) for span in self.sudo().card_span_ids}
        version = self.env['connect.card.detector']._detector_version()
        new = [
            dict(row, recording=self.id, origin=origin, detector_version=version)
            for row in rows
            if (row['reason'], row.get('start_ms', 0), row.get('end_ms', 0)) not in held]
        if new:
            self.env['connect.recording.span'].sudo().create(new)
        if self._has_unplaced_card_data():
            return 'unplaced'
        return 'found' if self.sudo().card_span_ids else 'clean'

    def _checked_values(self, state):
        return {
            'card_scan_state': state,
            'card_scanned_at': fields.Datetime.now(),
            'card_detector_version': self.env['connect.card.detector']._detector_version(),
            'card_check_attempts': 0,
        }

    def _checked_spans(self, rows):
        """Store the spans of a finished card check and return the values that record it."""
        try:
            with self.env.cr.savepoint():
                return self._checked_values(self._store_card_spans(rows))
        except Exception as error:
            reraise_if_concurrency_retry(error)
            return self._check_failed_values(error)

    def _check_failed_values(self, error):
        """A recording whose card check failed stays queued for a few tries."""
        # The exception type only: its message may quote the text.
        logger.warning('Card check did not finish for recording %s: %s',
                       self.id, type(error).__name__)
        attempts = self.card_check_attempts + 1
        return dict(self._checked_values('error'), card_check_attempts=attempts,
                    transcription_pending=attempts < MAX_CARD_ATTEMPTS)

    def _scan_for_card_data(self):
        """Transcribe to find card data only; keep spans, never the text."""
        self.ensure_one()
        client = self.env['connect.settings'].get_openai_client()
        if not client:
            logger.warning('OpenAI key is not set! Recordings are not checked for card data.')
            return False
        rows, price, failure = [], None, None
        try:
            response = self._request_transcription(client)
            _lines, rows = self._guard_transcript(response)
            price = self._get_transcription_price(response)
        except Exception as error:
            failure = error

        def store():
            if not self.exists():
                return
            if failure:
                values = self._check_failed_values(failure)
            else:
                values = {'transcription_price': price, 'transcription_pending': False}
                values.update(self._checked_spans(rows))
            self.write(values)
            if values['card_scan_state'] in ('found', 'unplaced'):
                self._mark_redaction_pending()

        write_result(self.env, store)
        return True

    def transcribe_recording(self, openai_api_key, summary_prompt):
        """Transcribe and summarize, storing the result or the reason it failed.

        A transient service failure queues the recording for another attempt
        while attempts are left; nothing is raised, so an override that
        catches errors cannot turn it into a permanent one.
        """
        self._check_transcription_access()
        result = {}
        rows = []
        check_error = failure = None
        before = (self.transcript, self.summary)
        retry = self.transcription_attempts + 1 < MAX_TRANSCRIPTION_ATTEMPTS
        try:
            client = self.env['connect.settings'].get_openai_client()
            response = self._request_transcription(client)
            result['transcription_price'] = self._get_transcription_price(response)
            try:
                segments, rows = self._guard_transcript(response)
            except Exception as error:
                check_error = error
            else:
                result['transcript'] = segments
                if self._is_summarizable(segments):
                    result.update(self.make_summary(client, summary_prompt, segments))
                result.setdefault('transcription_error', False)
        except Exception as error:
            if retry and self._is_transient_error(error):
                write_result(self.env, lambda: self._queue_transcription_retry(error))
                return
            result['transcription_error'] = self._analysis_error('Transcription', error)
            failure = error
        try:
            write_result(self.env, lambda: self._store_transcription(
                before, result, rows, check_error, failure))
        except Exception as error:
            if not (in_job(self.env) and is_concurrency_error(error) and result.get('transcript')
                    and not check_error):
                raise
            write_result(self.env, lambda: self._hold_transcription(before, result, rows))

    def _hold_transcription(self, before, result, rows):
        """Keep a paid result beside the recording, whose row is not written here."""
        if not self.exists():
            return
        logger.warning('The transcript of recording %s waits for the next run: '
                       'other writes kept it out', self.id)
        self.env['ir.attachment'].sudo().create({
            'name': 'unstored_transcription',
            'res_model': self._name, 'res_id': self.id, 'res_field': 'unstored_transcription',
            'raw': json.dumps({'before': before, 'result': result, 'rows': rows}).encode(),
        })
        wake_cron(self.env, 'connect.cron_transcribe_recordings',
                  fields.Datetime.now() + timedelta(minutes=1))

    def _store_held_transcription(self):
        """Store a result an earlier run could not. Returns True when there was one."""
        held = self.sudo().unstored_transcription
        if not held:
            return False
        held = json.loads(base64.b64decode(held))

        def store():
            self._store_transcription(held['before'], held['result'], held['rows'], None, None)
            if self.exists():
                self.sudo().unstored_transcription = False

        write_result(self.env, store)
        return True

    @api.depends('media_url', 'status', 'recording_attachment', 'provider_delete_pending')
    def _compute_can_save_copy(self):
        for rec in self:
            rec.can_save_copy = bool(
                rec.status == 'completed' and rec.media_url and rec._archive_mode() and rec._takes_audio()
                and not rec._archive_available() and not rec._archive_progress()[0])

    def action_save_copy(self):
        """Copy this recording into the storage the settings name, whether or not all recordings are."""
        self.ensure_one()
        if not self.env.user.has_group('connect.group_admin'):
            raise AccessError(_('Only Connect administrators can save a copy of a recording.'))
        rec = self.sudo()
        if not rec.can_save_copy:
            raise UserError(_('There is nothing to copy now: Connect holds a copy, one is on its way, or the audio is '
                              'withheld or gone.'))
        rec._request_archive_copy()
        return True

    def _request_archive_copy(self):
        """Queue the copy. The job deletes at the carrier only where the settings delete every archived recording."""
        self.write({'provider_delete_attempts': 0, 'provider_delete_next_at': False})
        self._enqueue_carrier_copy()

    def _verify_kept_copy(self):
        """Raise unless a copy we hold reads back intact, wherever the settings store new ones."""
        self.ensure_one()
        verify_attachment(self, 'recording_attachment')

    def _archive_progress(self):
        """(whether a copy of ours is on its way, why the last attempt failed) for the copy we do not hold yet."""
        self.ensure_one()
        return self.provider_delete_pending, self.provider_delete_error or ''

    def _audio_gone(self):
        """Whether the carrier removed the audio and we hold no copy, so no job has anything left to do."""
        self.ensure_one()
        return False

    def _audio_copied(self, address):
        """Our copy of the audio read from ADDRESS was just stored, whatever happened at the carrier meanwhile."""

    def _takes_audio(self):
        """Whether audio read earlier may still be stored: False once it is withheld or removed."""
        return True

    def _takes_transcript(self):
        """Whether a transcript of ours may still be stored on this recording."""
        return not self._uses_provider_transcript()

    def _store_transcription(self, before, result, rows, check_error, failure):
        """Store what a transcription returned. BEFORE is the text the recording held when it began."""
        if not self.exists():
            return
        values = dict(result)
        if check_error:
            values.update(self._check_failed_values(check_error))
        elif self._card_guard_enabled():
            if 'transcript' in values:
                values.update(self._checked_spans(rows))
            elif self.card_scan_state in ('not_scanned', 'error'):
                values.update(self._check_failed_values(failure))
        if check_error or 'transcript' in values and values.get('card_scan_state') == 'error':
            values.pop('summary', None)
            values.update(transcript=WITHHELD, transcription_error='Card check did not finish')
        # Text a provider delivered during the work stays.
        if self.transcript != before[0] or not self._takes_transcript():
            for name in ('transcript', 'summary', 'transcription_error'):
                values.pop(name, None)
        elif self.summary != before[1]:
            values.pop('summary', None)
        values.setdefault('transcription_pending', False)
        values.update(transcription_attempts=0, transcription_retry_at=False)
        if 'transcription_price' in values:
            # Only the server-generated billing field needs elevated rights.
            self.sudo().transcription_price = values.pop('transcription_price')
        self.write(values)
        if rows:
            self._mark_redaction_pending()
        self._delete_after_successful_transcription()

    def _queue_transcription_retry(self, error):
        """Leave the recording to the transcription cron, after a growing wait."""
        self.ensure_one()
        attempts = self.transcription_attempts
        logger.warning('Transcription of recording %s is tried again: %s', self.id, type(error).__name__)
        self.write({
            'transcription_pending': True,
            'transcription_error': False,
            'transcription_attempts': attempts + 1,
            'transcription_retry_at': fields.Datetime.now() + timedelta(
                seconds=self._transcription_retry_delay(attempts)),
        })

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

    def _summary_values(self):
        """What each placeholder of a summary prompt stands for on this recording.

        The recording can be unsaved, or absent. The contact of the call is on
        the far side of it: the caller of an incoming call, else the one called.
        """
        recording = self.sudo()
        call = recording.call
        direction = call.direction or 'unknown'
        caller_number = recording.caller_number or call.caller or ''
        called_number = recording.called_number or call.called or ''
        contact = (call.partner or recording.partner).display_name
        contact_called = direction == 'outgoing'
        caller = recording.caller_user.display_name
        called = recording.called_user.display_name
        return {
            'caller_name': (not contact_called and contact) or caller or caller_number or 'Unknown Caller',
            'called_name': (contact_called and contact) or called or called_number or 'Unknown',
            'caller_number': caller_number or 'unknown number',
            'called_number': called_number or 'unknown number',
            'direction': direction,
            'number_name': (caller_number if contact_called else called_number) or 'This number',
            'number_description': 'our phone number',
        }

    def _summary_messages(self, summary_prompt, transcript):
        """The messages that ask for a summary of TRANSCRIPT.

        The placeholders of the prompt are filled from the call, and one the
        call knows nothing about is left out. A prompt that places the
        transcript itself, once, is the only message; any other is followed by it.
        """
        values = dict(self._summary_values(), transcript=transcript)

        def fill(match):
            name = match['name']
            value = values.pop(name, '') if name == 'transcript' else values.get(name)
            return str(value or '')

        contents = [SUMMARY_PLACEHOLDER_RE.sub(fill, summary_prompt or '')]
        if 'transcript' in values:
            contents.append(transcript)
        return [{'role': 'user', 'content': content} for content in contents]

    def make_summary(self, client, summary_prompt, transcript):
        logger.info('Make summary!')
        try:
            guard = self._card_guard_enabled()
            extra = self.env['connect.card.detector']._extra_detectors() if guard else []
            if guard:
                transcript = mask_text(transcript, extra)[0]
            model = self._get_completion_model()
            max_tokens = int(os.environ.get('OPENAI_COMPLETION_MAX_TOKENS', 4096))
            completion_params = {
                'model': model,
                'messages': self._summary_messages(summary_prompt, transcript),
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
            summary = response.choices[0].message.content.strip('\n\n')
            return {'summary': mask_html(summary, extra)[0] if guard else summary}
        except Exception as e:
            return {'transcription_error': self._analysis_error('Summary', e)}

    def _analysis_error(self, operation, error):
        """The reason kept on the record and in the log, free of secrets.

        An exception message can carry a signed URL or card data, so URLs are
        cut to their host and card data is masked. The traceback is logged as
        frames only, because its last line repeats the raw message.
        """
        reason = mask_text(redact_urls(str(error)))[0]
        message = '%s failed (%s): %s' % (operation, type(error).__name__, reason)
        logger.warning(
            '%s for recording %s: %s\n%s', operation, self.id, message[:500],
            ''.join(traceback.format_tb(error.__traceback__)))
        return message[:250]

    @api.model
    def _is_summarizable(self, transcript):
        """True when the transcript has enough words to summarize."""
        words = re.findall(r'\w+', TIMESTAMP_RE.sub(' ', transcript or ''))
        return len(words) >= MIN_SUMMARY_WORDS

    def _check_transcription_access(self):
        """A person may transcribe a recording they can read.

        Their own recordings are readable to them through the record rules; the
        transcription itself then writes as the system.
        """
        self.ensure_one()
        self.check_access('read')

    def _uses_provider_transcript(self):
        """Whether this recording receives its transcript from the provider."""
        return False

    def _summary_only(self):
        """Do not send the recording to speech recognition."""
        return self._uses_provider_transcript()

    def _check_transcription_ready(self):
        """Raise the reason a person's request for a transcript cannot be met now."""
        if not self.env['connect.settings'].sudo().get_param('openai_api_key'):
            raise ValidationError(_('OpenAI key is not set!'))
        if not self._summary_only() and not self.audio_available:
            raise ValidationError(_('Recording is not available yet!'))

    def action_transcribe(self):
        """Ask the transcription job for the text of this recording.

        One that has its text, or that already waits for the job, is not sent
        a second time.
        """
        self._check_transcription_access()
        recording = self.sudo()
        written = recording.summary if recording._summary_only() else recording.transcript
        if written and not recording.transcription_error:
            return
        recording._check_transcription_ready()
        if recording.transcription_pending and recording.transcription_requested:
            return
        values = {'transcription_requested': True, 'transcription_pending': True, 'transcription_retry_at': False}
        if not recording.transcription_pending:
            values['transcription_attempts'] = 0
        recording.write(values)

    def get_transcript(self, fail_silently=False):
        self._check_transcription_access()
        recording = self.sudo()
        summary_only = recording._summary_only()
        if summary_only and (recording.summary or not recording._is_summarizable(recording.transcript)):
            return False
        openai_key = self.env['connect.settings'].sudo().get_param('openai_api_key')
        if fail_silently and not openai_key:
            logger.warning('OpenAI key is not set! Transcription will not be available.')
            return False
        recording._check_transcription_ready()
        pbx_user = recording.call.answered_pbx_user or recording.call.caller_pbx_user
        summary_prompt = pbx_user.summary_prompt or self.env['connect.settings'].get_param('summary_prompt')
        if summary_only:
            try:
                client = self.env['connect.settings'].get_openai_client()
                result = recording.make_summary(client, summary_prompt, recording.transcript)
            except Exception as error:
                result = {'transcription_error': recording._analysis_error('Summary', error)}
            result.setdefault('transcription_error', False)
            result['transcription_pending'] = False

            def store():
                if not recording.exists() or recording.summary:
                    # An insight delivered by the provider during the work stays.
                    return False
                recording.write(result)

            return write_result(self.env, store)
        recording.transcribe_recording(openai_key, summary_prompt)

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
            or self.card_scan_state == 'error'
        ):
            return False
        delete_recording = self.env['connect.settings'].sudo().get_param(
            'delete_recording_after_transcription'
        )
        if not delete_recording:
            return False
        return self._remove_processed_audio()

    def _remove_processed_audio(self):
        """Remove a recording whose analysis is durable on its call.

        A provider that must keep the record owning the results overrides this.
        Card data stretches, marks and the archive copy go with the record
        through their own unlink paths.
        """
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
        guarded = [
            self._mask_card_fields(vals, 'connect.recording create') for vals in vals_list]
        vals_list = [self._queue_withheld(vals) for vals, _hits in guarded]
        if self.env.context.get('skip_transcription'):
            recs = super().create(vals_list)
        else:
            recs = super(Recording, self.with_context(
                mail_create_nosubscribe=True, mail_create_nolog=True)).create(vals_list)
            if self._transcription_wanted():
                # Defer transcription to _cron_transcribe_recordings. Running
                # the Whisper + GPT round trip inline blocked the provider
                # webhook that created the recording (timeout -> retry ->
                # duplicate processing) and was only survivable via a
                # mid-create cr.commit() that broke the caller transaction's
                # atomicity. The flag is the cron's work queue instead.
                recs.filtered(lambda r: r._auto_transcribe()).transcription_pending = True
        recs.filtered('transcription_pending')._wake_transcription()
        for rec, (_vals, hits) in zip(recs, guarded):
            if hits:
                rec._record_backstop_hits(hits)
        recs._mark_redaction_pending()
        recs._queue_provider_delete()
        return recs

    @api.model
    def _transcription_wanted(self):
        """True when every new recording is transcribed, for its text or to find card data."""
        settings = self.env['connect.settings'].sudo()
        return bool(settings.get_param('transcript_calls') or (
            self._card_guard_enabled() and settings.get_param('card_guard_scan_all')))

    def _auto_transcribe(self):
        """Provider policy can further restrict the global opt-in."""
        return not self.transcript

    @api.model
    def _cron_transcribe_recordings(self, limit=20):
        """Transcribe recordings queued by create() (transcription_pending).

        Runs out of the request path so a slow OpenAI round trip never
        blocks a provider webhook. A result is stored in a short transaction
        of its own, and a recording that fails does not stop the batch. A
        recording with no call yet waits for the callback that links it.
        """
        now = fields.Datetime.now()
        # The first silencing attempt for pause and stop finishes first, so
        # the audio sent for transcription is the silenced one. Recordings
        # waiting for it do not use up the batch.
        pending = self.search([
            ('transcription_pending', '=', True),
            '|', ('transcription_retry_at', '=', False),
            ('transcription_retry_at', '<=', now),
            '|', '|', ('card_scan_state', '!=', 'error'), ('transcription_requested', '=', True),
            ('card_scanned_at', '<', now - CARD_RETRY_WAIT),
            '|', ('call', '!=', False), ('create_date', '<=', now - SETTLE_WAIT),
        ]).filtered(
            lambda rec: not (rec.redaction_state == 'pending' and rec._mark_spans()))
        with job_transaction(self.env):
            for rec in pending[:limit]:
                if run_item(self.env, rec._process_pending_transcription, rec._transcription_raised):
                    run_item(self.env, rec._leave_transcription_queue, rec._transcription_raised)
        if len(pending) > limit:
            wake_cron(self.env, 'connect.cron_transcribe_recordings',
                      fields.Datetime.now() + timedelta(minutes=1))

    def _leave_transcription_queue(self):
        """Clear the queue flag, whether or not the recording got a transcript.

        Only a bounded retry of a transient failure and a card check that did
        not finish stay queued.
        """
        def store():
            waiting = self.exists() and self.transcription_retry_at and (
                self.transcription_retry_at > fields.Datetime.now())
            if (self.exists() and self.transcription_pending
                    and self.card_scan_state != 'error' and not waiting
                    and not self.sudo().unstored_transcription):
                self.transcription_pending = False

        write_result(self.env, store)

    def _transcription_raised(self, error):
        logger.error('Cron transcript error for recording %s', self.id, exc_info=error)
        if not self.exists():
            return
        if is_concurrency_error(error):
            self._queue_transcription_retry(error)
        elif self.card_scan_state == 'error':
            self.write(self._check_failed_values(error))
        else:
            values = {'transcription_pending': False}
            if self.transcription_requested:
                values['transcription_error'] = self._analysis_error('Transcription', error)
            self.write(values)

    def _process_pending_transcription(self):
        self.ensure_one()
        if self._store_held_transcription():
            return
        requested = self.transcription_requested
        if (self.transcript and self.card_scan_state != 'error' and not self._summary_only()
                and not (requested and self.transcription_error)):
            return
        if self._card_scan_only() and not requested:
            self._scan_for_card_data()
            return
        self.get_transcript(fail_silently=not requested)
        # Transcription rules choose which calls get a transcript, not which
        # are checked for card data.
        if (self.exists() and self.card_scan_state in ('not_scanned', 'error')
                and not self.transcript and not self.transcription_error
                and self._card_guard_enabled()
                and self.env['connect.settings'].sudo().get_param('card_guard_scan_all')
                and 'connect.transcription_rule' in self.env
                and not self.env['connect.transcription_rule'].sudo().check_rules(
                    self.call.caller, self.call.called)):
            self._scan_for_card_data()

    # Backstop: every writer of transcript and summary text passes here,
    # including those that never go through transcribe_recording.

    @api.model
    def _mask_card_fields(self, vals, writer):
        """``(vals with card data masked, {field: hits})``."""
        fields_present = [name for name in CARD_TEXT_FIELDS if vals.get(name)]
        if not fields_present or not self._card_guard_enabled():
            return vals, {}
        vals, found = dict(vals), {}
        extra = self.env['connect.card.detector']._extra_detectors()
        for name in fields_present:
            try:
                mask = mask_html if name == 'summary' else mask_text
                masked, hits = mask(vals[name], extra)
            except Exception as error:
                logger.warning('Card check did not finish on %s, field %s withheld: %s',
                               writer, name, type(error).__name__)
                vals[name] = WITHHELD
                continue
            if hits:
                vals[name] = masked
                found[name] = hits
        if found:
            logger.warning('Card data masked on %s, field %s', writer, ', '.join(found))
        return vals, found

    @api.model
    def _queue_withheld(self, vals):
        """Queue a new card check for text the write backstop had to withhold."""
        if 'card_scan_state' in vals or WITHHELD not in (
                vals.get('transcript'), vals.get('summary')):
            return vals
        return dict(vals, card_scan_state='error', card_scanned_at=fields.Datetime.now(),
                    transcription_pending=True)

    def _record_backstop_hits(self, found):
        """Flag audio that holds card data for which no time is known.

        A stored stretch of the same kind may be another number, so every
        finding in a later text is unplaced.
        """
        for rec in self:
            state = rec._store_card_spans(
                [{'reason': 'unplaced', 'placed_by': 'none', 'confidence': 'low'}],
                origin='backstop')
            rec.write(rec._checked_values(state))
            if not rec._redaction_spans():
                rec._redaction_failed(UNPLACED_NOTE)
            else:
                rec._mark_redaction_pending()

    @api.depends('duration')
    def _get_duration_human(self):
        for record in self:
            if record.duration is not None:
                minutes = record.duration // 60
                seconds = record.duration % 60
                record.duration_human = '{:02}:{:02}'.format(minutes, seconds)
            else:
                record.duration_human = "00:00"

    def _shareable_analysis(self):
        """Only these recordings can publish results on the linked call."""
        return self

    @api.constrains('call', 'transcript', 'summary')
    def _sync_analysis_to_call(self):
        for rec in self._shareable_analysis().filtered('call'):
            recordings = self.search(
                [('call', '=', rec.call.id)], order='id desc'
            )._shareable_analysis()
            vals = {}
            latest_transcript = recordings.filtered('transcript')[:1]
            latest_summary = recordings.filtered('summary')[:1]
            for field, latest in [('transcript', latest_transcript), ('summary', latest_summary)]:
                source = field + '_recording_id'
                if rec == latest and rec.id >= rec.call[source]:
                    if rec.call[field] != rec[field]:
                        vals[field] = rec[field]
                    if rec.call[source] != rec.id:
                        vals[source] = rec.id
            if vals:
                rec.call.with_user(SUPERUSER_ID).write(vals)
