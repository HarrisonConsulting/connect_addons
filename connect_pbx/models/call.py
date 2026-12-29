# -*- coding: utf-8 -*-
"""Audio-layer wiring for calls.

A call gets its spoken prompts from the TTS abstraction, and a voicemail
left on it is filed into a box and moved through a stage. Both are audio
layer concerns declared on top of the provider-neutral call record.
"""

import logging
import os
import re
from datetime import timedelta
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from odoo import Command, api, fields, models
from odoo.exceptions import UserError, ValidationError

from odoo.addons.connect.models.carrier_copy import redact_urls
from odoo.addons.connect.models.media_fetch import (
    RECORDING_MAX_BYTES, fetch_trusted_media, sniffed_audio_type)
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry
from odoo.addons.connect.tools.cron import wake_cron
from odoo.addons.connect.tools.job import job_transaction, run_item, write_result

_logger = logging.getLogger(__name__)

RECORDING_SID_RE = re.compile(r'/Recordings/(RE[0-9a-fA-F]{32})(?:\.\w+)?/?(?:[?#].*)?$')

# Failed downloads after which a voicemail stays at the carrier only.
MAX_STORE_ATTEMPTS = 8

# What a person handling a voicemail changes from the queue: its stage, who
# has it, the notes and the transcript. Nothing else about the call.
VOICEMAIL_HANDLING_FIELDS = frozenset({
    'voicemail_stage_id', 'voicemail_assignee_ids', 'summary', 'voicemail_transcript',
})


def recording_sid_from_url(url):
    """The recording reference a recording URL ends in, or False."""
    m = RECORDING_SID_RE.search(url or '')
    return m.group(1) if m else False


class Call(models.Model):
    _name = 'connect.call'
    _inherit = ['connect.call', 'connect.tts.mixin']

    voicemail_stage_id = fields.Many2one(
        'connect.voicemail_stage', string='Stage', index=True, tracking=True,
        group_expand='_group_expand_voicemail_stage',
        help='Handling stage of the voicemail left on this call.',
    )
    voicemail_box_id = fields.Many2one(
        'connect.voicemail_box', ondelete='set null', string='Voicemail Box',
        index=True, tracking=True, readonly=True,
        help='Shared box this call belongs to. Set via the user or callflow that received the voicemail.')
    voicemail_assignee_ids = fields.Many2many(
        'res.users', 'connect_call_voicemail_assignee_rel', 'call_id', 'user_id',
        string='Assignees', domain="[('share', '=', False)]",
        help='Internal users responsible for handling this voicemail.',
    )
    voicemail_duration_human = fields.Char(
        compute='_compute_voicemail_duration_human', store=True,
        string='Message length',
        help='Length of the voicemail message as minutes and seconds.',
    )
    voicemail_transcript = fields.Text(
        string='Voicemail Transcript',
        help='Transcript generated for this voicemail.',
    )
    voicemail_transcription_requested = fields.Boolean(
        string='Voicemail Transcription Requested', readonly=True, copy=False, index=True,
        help='A person asked for the text of this voicemail and the job has not finished it.')
    voicemail_attachment_id = fields.Many2one(
        'ir.attachment', string='Voicemail File', ondelete='set null',
        readonly=True, copy=False,
        help='Stored voicemail media when external recording storage is enabled.',
    )
    voicemail_store_pending = fields.Boolean(
        string='Voicemail Waits for Storage', readonly=True, copy=False, index=True,
        help='The voicemail audio is still to be copied into our storage.')
    voicemail_store_attempts = fields.Integer(
        string='Voicemail Storage Attempts', readonly=True, copy=False,
        help='How many times copying the voicemail audio has failed.')
    voicemail_store_at = fields.Datetime(
        string='Next Voicemail Storage', readonly=True, copy=False,
        help='When copying the voicemail audio is tried next.')
    voicemail_email_pending = fields.Boolean(
        string='Voicemail Email Waits', readonly=True, copy=False, index=True,
        help='The voicemail email is sent after the first attempt to store the audio, '
             'so that it links to the stored copy.')
    voicemail_sid = fields.Char(
        string='Voicemail SID', readonly=True, copy=False,
        help='Provider recording identifier for this voicemail.',
    )
    call_result = fields.Selection(
        [
            ('answered', 'Answered'),
            ('missed', 'Missed'),
            ('voicemail', 'Voicemail'),
            ('failed', 'Failed'),
            ('busy', 'Busy'),
        ],
        string='Result', compute='_compute_call_result', store=True,
        help='Call outcome the voicemail queue filters on.',
    )

    def _group_expand_voicemail_stage(self, stages, domain):
        return stages.search([])

    @api.model
    def _file_voicemail(self, call_sid, box):
        """File the call on ``call_sid`` into ``box`` as it goes to voicemail
        and return the call.

        Stamps the box only when the call has no box yet. The recording
        status webhook that follows carries only the call's leg reference, so
        this runs while the voicemail program is built.
        """
        if not call_sid:
            return self.browse()
        channel = self.env['connect.channel'].sudo().search(
            [('sid', '=', call_sid)], limit=1)
        call = channel.call.sudo()
        if call and box and not call.voicemail_box_id:
            call.voicemail_box_id = box.id
        return call

    @api.model
    def _first_voicemail_stage(self):
        return self.env['connect.voicemail_stage'].sudo().search([], limit=1)

    def _voicemail_queue_vals(self, recording_sid=False, stage=None):
        """Fields that put this voicemail in the queue. Only fills what is empty or new."""
        self.ensure_one()
        vals = {}
        if recording_sid and self.voicemail_sid != recording_sid:
            vals['voicemail_sid'] = recording_sid
        if stage and not self.voicemail_stage_id:
            vals['voicemail_stage_id'] = stage.id
        if not self.voicemail_assignee_ids and self.called_users:
            vals['voicemail_assignee_ids'] = [Command.set(self.called_users.ids)]
        return vals

    def _on_voicemail_arrival(self, recording_sid=False, *, announce=True):
        super()._on_voicemail_arrival(recording_sid, announce=announce)
        self.ensure_one()
        vals = {**self._unstored_voicemail_vals(),
                **self._voicemail_queue_vals(recording_sid, self._first_voicemail_stage())}
        if not self.answered_user and self.status != 'answered':
            vals['status'] = 'voicemail'
        self.write(vals)
        steps = ['_store_voicemail_if_configured']
        if announce:
            steps = ['_notify_voicemail_new', *steps, '_announce_voicemail_by_email']
        for step in steps:
            try:
                with self.env.cr.savepoint():
                    getattr(self, step)()
            except Exception as error:
                # A step lost to a concurrent write comes back when the callback is
                # replayed. Nothing has left yet: every message waits for the commit.
                reraise_if_concurrency_retry(error)
                _logger.exception('Voicemail %s failed for call %s', step, self.id)

    def _unstored_voicemail_vals(self):
        """Fields that forget a stored copy, which belongs to the voicemail before this one."""
        return {'voicemail_attachment_id': False}

    def _store_voicemail_if_configured(self):
        storage = self.env['connect.settings'].sudo().get_param('recording_storage')
        if storage and storage != 'twilio':
            self._queue_voicemail_storage()

    def _queue_voicemail_storage(self):
        """Leave the download to a job, so the carrier's request does not wait for it."""
        self.ensure_one()
        if not self.voicemail_url or self.voicemail_recording_id:
            return
        self.write({'voicemail_store_pending': True, 'voicemail_store_attempts': 0, 'voicemail_store_at': False})
        wake_cron(self.env, 'connect_pbx.cron_store_voicemails')

    def _announce_voicemail_by_email(self):
        """Email the voicemail, after the first attempt to store it when one is queued."""
        self.ensure_one()
        if self.voicemail_store_pending:
            self.voicemail_email_pending = True
        else:
            self._send_voicemail_email()

    @api.model
    def _cron_store_voicemails(self, limit=20):
        """Copy queued voicemails into our storage, and send the emails that wait for it."""
        due = self.search([
            '|', ('voicemail_email_pending', '=', True),
            '&', ('voicemail_store_pending', '=', True),
            '|', ('voicemail_store_at', '=', False), ('voicemail_store_at', '<=', fields.Datetime.now()),
        ], order='id', limit=limit)
        with job_transaction(self.env):
            for call in due:
                run_item(self.env, call._store_queued_voicemail, call._voicemail_storage_failed)
                run_item(self.env, call._send_queued_voicemail_email, call._voicemail_email_failed)
        if len(due) == limit:
            wake_cron(self.env, 'connect_pbx.cron_store_voicemails',
                      fields.Datetime.now() + timedelta(minutes=1))

    def _store_queued_voicemail(self):
        """Store the audio, unless the next attempt is not due yet."""
        if not self.exists() or not self.voicemail_store_pending or (
                self.voicemail_store_at and self.voicemail_store_at > fields.Datetime.now()):
            return
        url = self.voicemail_url
        # A run that ended between the two writes has stored the file already.
        if not self._voicemail_stored():
            self._store_voicemail_as_attachment()
            if (self.exists() and self.voicemail_url == url and not self._voicemail_stored()
                    and self._voicemail_card_state() == 'silenced'):
                raise ValueError('The silenced audio of the voicemail is not stored yet')

        def store():
            # Another voicemail that arrived during the download is still to be stored.
            if self.exists() and self.voicemail_url == url:
                self._end_voicemail_storage()

        write_result(self.env, store)

    def _end_voicemail_storage(self):
        """Leave the storage queue and let the delete job go on. It makes the copy when there is none."""
        self._voicemail_card_state(lock=True)
        self.voicemail_store_pending = False
        self._voicemail_recording()._queue_provider_delete()

    def _voicemail_storage_failed(self, error):
        """Try the download again after a growing wait, up to a number of attempts."""
        if not self.exists() or not self.voicemail_store_pending:
            return
        attempts = self.voicemail_store_attempts + 1
        reason = redact_urls(str(error) or type(error).__name__)
        if attempts >= MAX_STORE_ATTEMPTS:
            _logger.error('Voicemail of call %s is not stored after %s attempts: %s', self.id, attempts, reason)
            self.voicemail_store_attempts = attempts
            self._end_voicemail_storage()
            return
        _logger.warning('Voicemail of call %s is stored later: %s', self.id, reason)
        at = fields.Datetime.now() + timedelta(
            seconds=self.env['connect.recording']._transcription_retry_delay(attempts - 1))
        self.write({'voicemail_store_attempts': attempts, 'voicemail_store_at': at})
        wake_cron(self.env, 'connect_pbx.cron_store_voicemails', at)

    def _send_queued_voicemail_email(self):
        def send():
            if self.exists() and self.voicemail_email_pending:
                self.voicemail_email_pending = False
                self._send_voicemail_email()

        write_result(self.env, send)

    def _voicemail_email_failed(self, error):
        _logger.error('The email about the voicemail of call %s was not sent', self.id, exc_info=error)
        if self.exists():
            self.voicemail_email_pending = False

    @api.model
    def _file_voicemail_backlog(self, since, handled_before=None):
        """File the voicemails that arrived without it: queue and status. Sends nothing.

        One left before `handled_before` goes to the Completed stage, or stays
        out of the queue when there is no such stage. The box stays empty: a
        voicemail in no box is open to every Connect user, and one in a box
        only to its members.
        """
        calls = self.sudo().with_context(
            tracking_disable=True, mail_notrack=True, mail_create_nolog=True).search([
                ('voicemail_url', '!=', False), ('create_date', '>=', since),
                '|', ('voicemail_stage_id', '=', False), ('voicemail_sid', '=', False),
            ], order='id')
        first = self._first_voicemail_stage()
        handled = self.env.ref('connect_pbx.voicemail_stage_completed', raise_if_not_found=False)
        handled_before = fields.Datetime.to_datetime(handled_before)
        filed = 0
        for call in calls:
            stage = handled if handled_before and call.create_date < handled_before else first
            vals = call._voicemail_queue_vals(
                call.voicemail_sid or recording_sid_from_url(call.voicemail_url), stage)
            if not call.answered_user and call.status not in ('answered', 'voicemail'):
                vals['status'] = 'voicemail'
            if vals:
                call.write(vals)
                filed += 1
        return filed

    def _notify_voicemail_new(self):
        self.ensure_one()
        caller_display = self.partner.name if self.partner else (self.caller or 'Unknown')
        payload = {
            'call_id': self.id,
            'caller': caller_display,
            'duration': self.voicemail_duration or 0,
        }
        recipients = self.voicemail_assignee_ids or self.called_users
        recipients |= self.voicemail_box_id.member_ids
        # The user who triggered this already has an up-to-date screen.
        for user in recipients.filtered(lambda u: u.id != self.env.uid):
            self.env['bus.bus']._sendone(
                'connect_actions_{}'.format(user.id), 'voicemail_new', payload)

    @api.constrains('voicemail_attachment_id')
    def _check_voicemail_attachment(self):
        """A voicemail plays only a file attached to its own call."""
        for call in self.sudo():
            attachment = call.voicemail_attachment_id
            if attachment and (attachment.res_model != call._name or attachment.res_id != call.id):
                raise ValidationError('A voicemail plays only a file attached to its own call.')

    def _is_voicemail_audio(self, recording):
        """True when RECORDING holds the audio of this voicemail.

        A carrier may report one message twice, as the voicemail and as a
        recording of the call.
        """
        self.ensure_one()
        return bool(self.voicemail_url) and (
            recording == self.voicemail_recording_id
            or bool(recording.media_url) and recording.media_url == self.voicemail_url
            or bool(recording.sid) and recording.sid == self.voicemail_sid)

    def _voicemail_recording(self):
        """The recording behind this voicemail, linked to it or reported beside it."""
        self.ensure_one()
        call = self.sudo()
        return call.voicemail_recording_id or call.recording_ids.filtered(call._is_voicemail_audio)[:1]

    def _voicemail_stored(self):
        """True when this voicemail has a stored copy of its own."""
        self.ensure_one()
        return bool(self.sudo().voicemail_attachment_id)

    def _archived_voicemail_recording(self):
        """The recording behind this voicemail, when our archive holds its audio."""
        return self._voicemail_recording().filtered(
            lambda recording: recording._archive_available() and recording._takes_audio())

    def _voicemail_audio_kept(self):
        return (super()._voicemail_audio_kept() or self._voicemail_stored()
                or bool(self._archived_voicemail_recording()))

    def _own_voicemail_audio(self):
        """The bytes of the voicemail's own stored copy, or None."""
        return self.sudo().voicemail_attachment_id.raw or None

    def _recorded_voicemail_audio(self):
        """The bytes our archive holds of the recording behind this voicemail, or None."""
        recording = self._archived_voicemail_recording()
        return recording._download_recording_bytes() if recording else None

    def _first_readable_audio(self, *sources):
        for source in sources:
            try:
                audio = source()
            except Exception as error:
                reraise_if_concurrency_retry(error)
                _logger.warning('A kept copy of the voicemail of call %s cannot be read: %s',
                                self.id, type(error).__name__)
                continue
            if audio:
                return audio
        return None

    def _kept_voicemail_audio(self):
        return super()._kept_voicemail_audio() or self._first_readable_audio(
            self._own_voicemail_audio, self._recorded_voicemail_audio)

    def _fetch_voicemail_audio(self):
        """The audio to store: from the recording we archived, else from the carrier. None when refused.

        With card data in the recording, only its silenced audio is stored.
        """
        self.ensure_one()
        state = self._voicemail_card_state()
        if state in ('pending', 'failed'):
            return None
        audio = self._first_readable_audio(self._recorded_voicemail_audio)
        if audio or state == 'silenced':
            return audio
        settings = self.env['connect.settings'].sudo()
        if not settings._is_trusted_media_url(self.voicemail_url):
            _logger.warning('Voicemail media for call %s is not a trusted provider URL', self.id)
            return None
        return fetch_trusted_media(settings, self.voicemail_url, max_bytes=RECORDING_MAX_BYTES)[0]

    def _overwrite_voicemail_copy(self, audio):
        """Put AUDIO in place of the bytes this voicemail's own copy holds."""
        self.ensure_one()

        def store():
            attachment = self.exists().sudo().voicemail_attachment_id
            if attachment:
                attachment.write({'raw': audio, 'mimetype': sniffed_audio_type(audio) or 'audio/mpeg'})

        write_result(self.env, store)

    def _voicemail_card_state(self, lock=False):
        """How far the silencing of card data in the recording behind this voicemail is.

        With LOCK the recording stays as it is until this transaction ends. A
        silencing committed since the transaction began refuses it instead.
        """
        recording = self._voicemail_recording()
        if lock and recording:
            recording.flush_recordset(['redaction_state'])
            self.env.cr.execute('SELECT id FROM connect_recording WHERE id = %s FOR SHARE', [recording.id])
            recording.invalidate_recordset(['redaction_state'])
        return recording.redaction_state or 'none'

    def _voicemail_removed_at_carrier(self, url):
        """Whether the last voicemail lost its address, URL, because the carrier removed its audio."""
        sid = self.voicemail_sid
        return bool(not self.voicemail_url and sid and sid in url and self.sudo().recording_ids.filtered(
            lambda recording: recording.sid == sid and recording._takes_audio()))

    def _write_voicemail_copy(self, url, values, state):
        """Record the stored copy of the voicemail at URL, and let its carrier copy go.

        STATE is the card data state from before the audio was read. Audio read
        before card data was found is not kept. Returns whether it was.
        """
        def store():
            if not self.exists() or self.voicemail_url != url and not self._voicemail_removed_at_carrier(url):
                return False
            address = self.voicemail_url
            if not address:
                self.voicemail_url = url
            now = self._voicemail_card_state(lock=True)
            if now != state or now in ('pending', 'failed'):
                if not address:
                    self.voicemail_url = False
                return False
            self.write(values() if callable(values) else values)
            self._voicemail_recording()._queue_provider_delete()
            return True

        return write_result(self.env, store)

    def _store_voicemail_as_attachment(self):
        """Keep the voicemail audio as an attachment."""
        if not self:
            return
        self.ensure_one()
        if not self.voicemail_url or self.voicemail_recording_id:
            return
        url, state = self.voicemail_url, self._voicemail_card_state()
        audio = self._fetch_voicemail_audio()
        if not audio:
            return
        self._write_voicemail_copy(url, lambda: {
            'voicemail_attachment_id': self.env['ir.attachment'].sudo().create({
                'name': 'voicemail_{}.mp3'.format(self.voicemail_sid or self.id),
                'raw': audio,
                'res_model': self._name,
                'res_id': self.id,
                'mimetype': sniffed_audio_type(audio) or 'audio/mpeg',
            }).id}, state)
        return self.voicemail_attachment_id

    def _get_voicemail_listen_url(self):
        """URL the notification email links to. Storage modules override this."""
        self.ensure_one()
        if self.voicemail_recording_id:
            return '/connect/voicemail/{}'.format(self.id)
        if self.voicemail_attachment_id:
            return '/web/content/{}?download=false'.format(self.voicemail_attachment_id.id)
        storage = self.env['connect.settings'].sudo().get_param('recording_storage')
        if self._voicemail_audio_kept() or (
                storage and storage != 'twilio' and not (self.voicemail_url or '').startswith('/')):
            # The carrier copy may be gone by the time the email is read.
            return '/connect/voicemail/{}'.format(self.id)
        return self.voicemail_url

    def _send_voicemail_email(self):
        """Queue an email to the users who were called, when they have voicemail email on.

        The mail queue sends it once this transaction commits, so a callback that
        is replayed sends it once, and a slow mail server holds nothing up here.
        """
        self.ensure_one()
        if not self.voicemail_url:
            return
        template = self.env.ref(
            'connect_pbx.email_template_voicemail_notification', raise_if_not_found=False)
        if not template:
            return
        url = self._get_voicemail_listen_url()
        if url and url.startswith('/'):
            url = self.get_base_url() + url
        queued = False
        for user in self.called_users.sudo():
            if not user.email or not user.connect_user.voicemail_email_enabled:
                continue
            sender = self.env.company.email or user.company_id.email
            if not sender:
                _logger.warning(
                    'Voicemail %s was not emailed: company "%s" has no email address to send from. '
                    'Set one in Settings, Companies.', self.id, user.company_id.name)
                continue
            template.sudo().with_context(voicemail_listen_url=url).send_mail(
                self.id,
                email_layout_xmlid='mail.mail_notification_layout',
                force_send=False,
                email_values={
                    'email_to': user.email,
                    'email_from': sender,
                })
            queued = True
        if queued:
            self.env.ref('mail.ir_cron_mail_scheduler_action').sudo()._trigger()

    def process_call_event(self, channel, error_data=None, **options):
        call_id = super().process_call_event(channel, error_data, **options)
        # A user's voicemails land in that user's box.
        if (channel.call and not channel.call.voicemail_box_id
                and channel.called_pbx_user.voicemail_box_id):
            channel.call.voicemail_box_id = channel.called_pbx_user.voicemail_box_id
        return call_id

    @api.depends('voicemail_url', 'status', 'direction', 'answered_user')
    def _compute_call_result(self):
        for record in self:
            if record.voicemail_url:
                record.call_result = 'voicemail'
            elif record.status == 'busy':
                record.call_result = 'busy'
            elif record.status in ('failed', 'canceled'):
                record.call_result = 'failed'
            elif record.direction == 'incoming' and not record.answered_user:
                record.call_result = 'missed'
            else:
                record.call_result = 'answered'

    def _voicemail_handling_domain(self):
        """Voicemails a Connect user may handle: their box's, or one filed in no box.
        Read access already reaches these through connect_call_user_rule."""
        return [
            ('voicemail_url', '!=', False),
            '|', ('voicemail_box_id', '=', False),
                 ('voicemail_box_id.member_ids', 'in', [self.env.uid]),
        ]

    def _may_handle_voicemails(self):
        """Whether this user handles the voicemails of these calls, which they may not write otherwise."""
        user = self.env.user
        if user.share or not user.has_group('connect.group_user'):
            return False
        self.check_access('read')
        return self.sudo().filtered_domain(self._voicemail_handling_domain()) == self.sudo()

    def _check_voicemail_handling(self):
        denied = self - self._filtered_access('write')
        if denied and not denied._may_handle_voicemails():
            denied.check_access('write')

    def write(self, vals):
        if self.env.su or not vals or not set(vals) <= VOICEMAIL_HANDLING_FIELDS:
            return super().write(vals)
        denied = self - self._filtered_access('write')
        if not denied:
            return super().write(vals)
        if not denied._may_handle_voicemails() or not self._assignee_commands_allowed(vals):
            return super().write(vals)  # raises the usual AccessError
        allowed = self - denied
        if allowed:
            super(Call, allowed).write(vals)
        # sudo keeps env.uid, so tracking and chatter still name this user.
        return super(Call, denied.sudo()).write(vals)

    @api.model
    def _assignee_commands_allowed(self, vals):
        """Whether the assignee change in vals is safe to run elevated.

        Only link, unlink, set and clear are accepted, and only for active
        internal users. An update or create command would reach the user
        record itself, so it is left to the ordinary write, which refuses it.
        """
        commands = vals.get('voicemail_assignee_ids')
        if not commands:
            return True
        if not isinstance(commands, (list, tuple)):
            return False
        linked = set()
        for command in commands:
            if not isinstance(command, (list, tuple)) or not command:
                return False
            if command[0] == Command.LINK and len(command) > 1:
                linked.add(command[1])
            elif command[0] == Command.SET and len(command) > 2:
                linked.update(command[2] or [])
            elif command[0] not in (Command.UNLINK, Command.CLEAR):
                return False
        if not all(isinstance(uid, int) for uid in linked):
            return False
        users = self.env['res.users'].sudo().search([
            ('id', 'in', list(linked)), ('share', '=', False), ('active', '=', True)])
        return len(users) == len(linked)

    def action_assign_to_me(self):
        self.ensure_one()
        if self.env.user not in self.voicemail_assignee_ids:
            self.voicemail_assignee_ids = [Command.link(self.env.uid)]

    @api.depends('voicemail_duration')
    def _compute_voicemail_duration_human(self):
        for call in self:
            seconds = call.voicemail_duration or 0
            call.voicemail_duration_human = '{:02}:{:02}'.format(seconds // 60, seconds % 60)

    def action_transcribe(self):
        self.ensure_one()
        if self.recording:
            self.recording.action_transcribe()
        elif self.voicemail_url:
            self._request_voicemail_transcription()

    def _request_voicemail_transcription(self):
        """Ask the job for the text of this voicemail. A finished one is not sent again."""
        self.ensure_one()
        self._check_voicemail_handling()
        call = self.sudo()
        if call._voicemail_transcription_finished():
            return
        call.voicemail_transcription_requested = True
        call._queue_voicemail_transcription()

    def _voicemail_transcription_finished(self):
        self.ensure_one()
        return bool(self.voicemail_transcript)

    def _queue_voicemail_transcription(self):
        wake_cron(self.env, 'connect.cron_transcribe_recordings')

    @api.model
    def _transcribe_requested_voicemails(self, limit=20):
        """Write the text of the voicemails a person asked for."""
        calls = self.sudo().search([('voicemail_transcription_requested', '=', True)], order='id', limit=limit)
        with job_transaction(self.env):
            for call in calls:
                run_item(self.env, call._transcribe_voicemail, call._voicemail_transcription_failed)
        if len(calls) == limit:
            wake_cron(self.env, 'connect.cron_transcribe_recordings',
                      fields.Datetime.now() + timedelta(minutes=1))

    def _voicemail_transcription_failed(self, error):
        """Say why on the call. The button is offered again."""
        reason = self.env['connect.recording']._analysis_error('Voicemail transcription', error)
        if self.exists():
            self.voicemail_transcription_requested = False
            self._message_log(body=reason)

    def _download_voicemail_audio(self):
        """Write the voicemail audio to a temporary file and return its path.

        Audio we hold is read first: the voicemail's own copy, then the
        recording behind it. Provider credentials go only to an HTTPS URL of
        the provider that hosts the audio, with no userinfo. An address on our
        own site with no recording behind it has no audio to read.
        """
        self.ensure_one()
        if self.voicemail_recording_id:
            return self.voicemail_recording_id.sudo()._download_recording_audio()
        kept = self._kept_voicemail_audio()
        if kept:
            return self._voicemail_audio_file(kept)
        if not self.voicemail_url or self.voicemail_url.startswith('/'):
            return None
        media_url = urlsplit(self.voicemail_url)
        if media_url.scheme != 'https' or media_url.username or media_url.password:
            raise ValidationError(
                'Voicemail media must use an HTTPS provider URL without user credentials.')
        auth = self.env['connect.settings'].sudo()._get_media_auth(self.voicemail_url)
        if not auth:
            raise ValidationError(
                'Voicemail media must be hosted by the configured provider.')
        audio, _content_type = fetch_trusted_media(
            self.env['connect.settings'].sudo(), self.voicemail_url, max_bytes=RECORDING_MAX_BYTES)
        return self._voicemail_audio_file(audio)

    @staticmethod
    def _voicemail_audio_file(audio):
        with NamedTemporaryFile(delete=False, suffix='.mp3') as stream:
            stream.write(audio)
            return stream.name

    def _transcribe_voicemail(self):
        client = self.env['connect.settings'].get_openai_client()
        if not client:
            raise UserError('OpenAI key is not set!')
        url = self.voicemail_url
        path = None
        try:
            path = self._download_voicemail_audio()
            if not path:
                raise UserError('Voicemail audio not available')
            with open(path, 'rb') as audio_file:
                result = client.audio.transcriptions.create(
                    model='whisper-1', file=audio_file, response_format='text')
        finally:
            if path and os.path.exists(path):
                os.remove(path)

        def store():
            # Another voicemail that arrived during the work is still to be written.
            if self.exists() and self.voicemail_url == url:
                self.write({'voicemail_transcript': result if isinstance(result, str) else str(result),
                            'voicemail_transcription_requested': False})

        write_result(self.env, store)

    def action_view_partner(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'res.partner',
            'res_id': self.partner.id,
            'view_mode': 'form',
            'target': 'current',
        }
