import logging
from datetime import timedelta
from .media_html import audio_player
from odoo import fields, models, api, release, SUPERUSER_ID
from odoo.exceptions import AccessError, ValidationError
from ..compat import invalidate_read_access
from .settings import debug
from ..tools.concurrency import reraise_if_concurrency_retry
from ..tools.contact_contract import CATEGORIES

logger = logging.getLogger(__name__)

CALL_END_STATUSES = ['completed', 'busy', 'failed', 'no-answer', 'canceled']


class Call(models.Model):
    _name = 'connect.call'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Call'
    _order = 'id desc'

    name = fields.Char(compute='_get_name', help='Call label built from its parties and time.')
    started_at = fields.Datetime(
        string='Call started', required=True, index=True, readonly=True, copy=False,
        default=lambda self: self.env.cr.now(),
        help='Start of the original conversation. Delayed events can arrive after this time.',
        **({'init_storage': '_init_started_at'} if release.version_info[0] >= 20 else {}))
    routing_company_id = fields.Many2one(
        'res.company', ondelete='restrict', readonly=True, copy=False,
        groups='connect.group_admin,connect.group_webhook',
        help='Company whose number or route received the call. Business records '
             'the call creates or links belong to this company.')
    company_id = fields.Many2one(
        'res.company', compute='_compute_call_company', store=True, index=True, compute_sudo=True,
        help='Company the call belongs to: its routing company, else the contact\'s, '
             'else the company of the user who placed or answered it.')
    channels = fields.One2many('connect.channel', 'call', readonly=True,
        help='Legs of the call, one per party the carrier connected.')
    recording = fields.Many2one('connect.recording', compute='_get_recording_data',
        help='Latest recording of this call.')
    recording_ids = fields.One2many(
        'connect.recording', 'call', string='Recordings', readonly=True,
        help='Recordings captured for this call.')
    recording_transcription_error = fields.Char(
        compute='_compute_recording_transcription_error', string='Transcript failed',
        help='Why the latest recording could not be transcribed.')
    transcript = fields.Text(default='', help='Text transcript of the call recording.')
    # Source IDs outlive automatic audio deletion.
    transcript_recording_id = fields.Integer(
        copy=False, readonly=True,
        help='Recording the call transcript was copied from.')
    summary_recording_id = fields.Integer(
        copy=False, readonly=True,
        help='Recording the call summary was copied from.')
    recording_widget = fields.Html(compute='_get_recording_data', sanitize=False,
        help='Player for the latest recording.')
    recording_icon = fields.Html(compute='_get_recording_data', string='R',
        help='Icon shown in lists when the call has a recording.')
    summary = fields.Html(help='Summary of the conversation, written after the call.')
    called = fields.Char(readonly=True, help='Number or extension that was dialled.')
    caller = fields.Char(readonly=True, help='Number or extension the call came from.')
    parent_call = fields.Many2one('connect.call', ondelete='cascade', readonly=True,
        help='Call this call was transferred or forwarded from.')
    partner = fields.Many2one('res.partner', ondelete='set null', help='Contact the call is linked to.')
    tool_id = fields.Many2one(
        'connect.tool', ondelete='set null', string='System',
        help='The system that carried this call.',
    )
    line_key = fields.Char(
        compute='_compute_widget_line', string='Line Key',
        help='The phone line this call was on, as the person reading it knows '
             'that line. Empty when the line cannot be known.',
    )
    line_label = fields.Char(
        compute='_compute_widget_line', string='Line',
        help='The name of the phone line this call was on. Empty when the line '
             'cannot be known.',
    )
    partner_img = fields.Binary(related='partner.image_1920', string='Partner Image')
    direction = fields.Char(index=True, readonly=True, help='Whether the call came in or went out.')
    call_type = fields.Selection([
        ('phone', 'Phone'),
        ('whatsapp', 'WhatsApp')
    ], default='phone', index=True, help='Whether the call ran over the phone network or WhatsApp.')
    status = fields.Char(readonly=True, help='Final status the carrier reported for the call.')
    duration = fields.Integer(string='Seconds', readonly=True, help='Length of the call in seconds.')
    average_seconds = fields.Float(
        string='Average seconds', compute='_compute_average_seconds', store=True, aggregator='avg',
        help='Length of the call in seconds, averaged when calls are grouped.')
    contact_country = fields.Many2one(
        related='partner.country_id', string='Contact country', store=True,
        help='Country of the contact the call is linked to.')
    duration_minutes = fields.Float(string='Minutes', compute='_get_duration_human', store=True,
        help='Length of the call in minutes.')
    duration_human = fields.Char(compute='_get_duration_human', string='Duration', store=True,
        help='Length of the call, written as minutes and seconds.')
    caller_pbx_user = fields.Many2one('connect.user', ondelete='set null', string='Caller PBX User', readonly=True,
        help='Phone user who placed the call.')
    answered_pbx_user = fields.Many2one('connect.user', ondelete='set null', string='Answered PBX User', readonly=True,
        help='Phone user who answered the call.')
    called_pbx_users = fields.Many2many('connect.user', readonly=True, help='Phone users the call rang.')
    caller_user = fields.Many2one('res.users', string='Caller User', ondelete='set null', readonly=True,
        help='Odoo user who placed the call.')
    caller_user_img = fields.Binary(related='caller_user.image_1920')
    called_users = fields.Many2many('res.users', readonly=True, help='Odoo users the call rang.')
    answered_user = fields.Many2one('res.users', ondelete='set null', string='Answered User', readonly=True,
        help='Odoo user who answered the call.')
    answered_user_img = fields.Binary(related='answered_user.image_1920', string='Answered User Avatar')
    scheduled_datetime = fields.Datetime(help='Date and time the call is scheduled for.')
    voicemail_url = fields.Char(readonly=True, help='Address of the voicemail the caller left.')
    voicemail_recording_id = fields.Many2one(
        'connect.recording', string='Voicemail recording', ondelete='set null', readonly=True, copy=False,
        index='btree_not_null',
        help='The recording that holds the voicemail audio, when Connect keeps it.')
    voicemail_duration = fields.Integer(readonly=True, help='Length of the voicemail in seconds.')
    voicemail_icon = fields.Html(compute='_get_voicemail_icon', string='V', store=True,
        help='Icon shown in lists when the caller left a voicemail.')
    voicemail_card_data = fields.Boolean(
        string='Voicemail audio holds card data', readonly=True, copy=False, index=True,
        help='The voicemail transcript held card data. The voicemail audio is not silenced.')
    voicemail_widget = fields.Html(compute='_get_voicemail_widget', string='VoiceMail', sanitize=False,
        help='Player for the voicemail.')
    ref = fields.Reference(selection=[('res.partner', 'Partner')], compute='_get_ref',
        help='Contact record the call is linked to.')
    # The record a click-to-call was started from (any mail.thread model).
    # Its chatter, and its contact's, receive the call log and the summary.
    origin_model = fields.Char(
        string='Origin Model', readonly=True, index=True, groups='connect.group_admin,connect.group_webhook',
        help='Model of the record a click-to-call was started from.')
    origin_res_id = fields.Many2oneReference(
        string='Origin Record ID', model_field='origin_model', readonly=True,
        groups='connect.group_admin,connect.group_webhook',
        help='Id of the record a click-to-call was started from.')
    origin_ref = fields.Reference(
        string='Called From', selection='_selection_origin_models',
        compute='_compute_origin_ref', help='Record a click-to-call was started from.')
    has_error = fields.Boolean(index=True, help='Set when the carrier reported an error for this call.')
    error_code = fields.Char(readonly=True, help='Error code the carrier reported.')
    error_message = fields.Text(readonly=True, help='Error message the carrier reported.')
    ai_disclosure_text = fields.Text(
        string='AI disclosure', readonly=True,
        help='The disclosure said first on this AI call, as it was said.')
    ai_disclosed_at = fields.Datetime(
        string='Disclosed at', readonly=True,
        help='When the AI call with its disclosure was placed or answered.')
    ai_consent_id = fields.Many2one(
        'connect.contact.consent', string='Consent used', readonly=True, ondelete='restrict',
        help='The consent that allowed this AI call.')
    ai_call_category = fields.Selection(
        [(c, c.replace('_', ' ').capitalize()) for c in CATEGORIES], string='AI call purpose',
        readonly=True,
        help='The purpose this AI call was allowed for; it is decided again for the same purpose when answered.')

    def _record_ai_disclosure(self, text, consent=None, category=None):
        """Record the disclosure said first on this AI call, the consent
        behind it and the purpose it was allowed for."""
        vals = {
            'ai_disclosure_text': text,
            'ai_disclosed_at': fields.Datetime.now(),
            'ai_consent_id': consent.id if consent else False,
        }
        if category:
            vals['ai_call_category'] = category
        self.sudo().write(vals)

    def _widget_tool(self):
        """The tool this call was on: its stamp, or a provider's claim."""
        self.ensure_one()
        return self.tool_id or self._widget_tool_claim()

    def _widget_tool_claim(self):
        """A provider's read-time answer for a row with no stamp, or no tool.

        An override claims a row only on the provider's own mark and otherwise
        calls super, so the order providers load in does not matter. A row with
        no mark has no tool, because nothing is ever guessed or written back.
        """
        self.ensure_one()
        return self.env['connect.tool']

    def _widget_gone_line_key(self):
        """The line this call was on, when it is known and the reader holds no tool.

        A key none of the reader's lines has makes a redial say the line has gone,
        which is the point: empty would mean nobody knows, and the redial would go
        out on the visible selection. An override answers only on its own mark.
        """
        self.ensure_one()
        return False

    @api.depends('tool_id')
    @api.depends_context('uid')
    def _compute_widget_line(self):
        for call in self:
            tool = call._widget_tool()
            call.line_key = (
                self.env['connect.user']._phone_line_identity(tool) if tool
                else call._widget_gone_line_key())
            call.line_label = tool.name

    def _init_started_at(self):
        # Keep each historical call in its original reporting period on upgrade.
        self.env.cr.execute("""
            UPDATE connect_call
               SET started_at = COALESCE(create_date, CURRENT_TIMESTAMP AT TIME ZONE 'UTC')
             WHERE started_at IS NULL
        """)

    if release.version_info[0] < 20:
        def _init_column(self, column_name):
            if column_name == 'started_at':
                return self._init_started_at()
            return super()._init_column(column_name)

    @api.depends('status', 'direction', 'started_at')
    @api.depends_context('tz', 'uid')
    def _get_name(self):
        for rec in self:
            try:
                started = fields.Datetime.context_timestamp(rec, rec.started_at)
                formatted_time = fields.Datetime.to_string(started)
                rec.name = '{} {} call at {}'.format(rec.status, rec.direction, formatted_time).capitalize()
            except Exception:
                logger.exception('Call name compute error:')
                rec.name = str(rec.id)

    @api.model
    def _selection_origin_models(self):
        return [(m.model, m.name) for m in self.env['ir.model'].sudo().search([])]

    @api.depends('origin_model', 'origin_res_id')
    @api.depends_context('uid', 'company')
    def _compute_origin_ref(self):
        for rec in self:
            origin = rec._get_origin_record()
            rec.origin_ref = '{},{}'.format(origin._name, origin.id) if origin else False

    def _get_origin_record(self):
        """The click-to-call origin record, or None if unset or deleted."""
        self.ensure_one()
        model, key = self.sudo().origin_model, self.sudo().origin_res_id
        if not model or not key or model not in self.env:
            return None
        record = self.env[model].browse(key).exists()
        return record if record and record.has_access('read') else None

    def _assign_originate_origin(self):
        """Claim the pending click-to-call origin of the calling PBX user."""
        for call in self:
            if call.sudo().origin_model or call.direction != 'outgoing':
                continue
            pbx_user = call.caller_pbx_user or call.caller_user.connect_user[:1]
            if not pbx_user:
                continue
            origin = pbx_user.sudo()._pop_originate_origin(call.called)
            if origin:
                call.write({
                    'origin_model': origin['model'],
                    'origin_res_id': origin['res_id'],
                })

    def _match_call_records(self):
        """Let bridges link existing records even on a terminal first event."""
        self.ensure_one()

    def _routed_business_model(self, model):
        """Scope optional business bridges even when a webhook runs as sudo."""
        self.ensure_one()
        self.check_access('read')
        company = self.sudo().routing_company_id
        if not company:
            return self.env[model]
        if not self.env.su and company.id not in self.env.companies.ids:
            raise AccessError('Select the company that owns this call.')
        return self.env[model].with_context(allowed_company_ids=[company.id], connect_scoped_call=True)

    def _routed_assignee(self, user_id):
        company = self.sudo().routing_company_id
        if not company or not user_id:
            return user_id
        user = self.env['res.users'].sudo().browse(user_id)
        if user.active and not user.share and company in user.company_ids:
            return user_id
        return False

    @api.constrains('voicemail_recording_id')
    def _check_voicemail_recording(self):
        """A voicemail plays only a recording of its own call."""
        for call in self.sudo():
            if call.voicemail_recording_id and call.voicemail_recording_id.call != call:
                raise ValidationError('A voicemail plays only a recording of its own call.')

    def _check_routed_document(self, document):
        company = self.sudo().routing_company_id
        if not company or not document:
            return
        record = document.sudo()
        if (record.company_id != company or
                (record.partner_id.company_id and record.partner_id.company_id != company)):
            raise ValidationError('Select a record in the company that owns this call.')

    def _get_registration_targets(self):
        """Records whose chatter receives this call's log and summary.

        Core returns the click-to-call origin and the call's partner. Bridge
        modules (connect_crm, connect_sale, ...) append their linked record.
        Contacts of these records are added and duplicates removed by
        _get_registration_records().
        """
        self.ensure_one()
        targets = []
        origin = self._get_origin_record()
        if origin:
            targets.append(origin)
        if self.partner:
            targets.append(self.partner)
        return targets

    @api.model
    def _get_record_contact(self, record):
        """The contact (res.partner) a record points to, if it has one."""
        if record._name == 'res.partner':
            return None
        for fname in ('partner_id', 'partner'):
            field = record._fields.get(fname)
            if field and field.type == 'many2one' and field.comodel_name == 'res.partner':
                return record[fname] or None
        return None

    def _get_registration_records(self):
        """Registration targets plus their contacts, chatter-capable and
        without duplicates, in a stable order."""
        self.ensure_one()
        records, seen = [], set()
        for target in self._get_registration_targets():
            for rec in (target, self._get_record_contact(target)):
                if not rec or not hasattr(rec, 'message_post'):
                    continue
                key = (rec._name, rec.id)
                if key in seen:
                    continue
                seen.add(key)
                records.append(rec)
        return records

    @api.depends('partner')
    def _get_ref(self):
        for rec in self:
            if rec.partner:
                rec.ref = 'res.partner,{}'.format(rec.partner.id)
            else:
                rec.ref = False

    @api.depends('recording_ids.transcription_error')
    def _compute_recording_transcription_error(self):
        for rec in self:
            latest = max(rec.recording_ids, key=lambda r: r.id, default=None)
            rec.recording_transcription_error = latest.transcription_error if latest else False

    def _get_recording_data(self):
        recordings = self.env['connect.recording'].search([('call', 'in', [k.id for k in self])])
        for rec in self:
            recording = recordings.filtered(lambda x: x.call.id == rec.id)
            if recording:
                recording = max(recording, key=lambda x: x.id)
                rec.recording = recording
                rec.recording_icon = '<span class="fa fa-file-sound-o"/>'
                rec.recording_widget = recording.recording_widget
            else:
                rec.recording_icon = ''
                rec.recording = False
                rec.recording_widget = ''

    def _on_voicemail_arrival(self, recording_sid=False, *, announce=True):
        """Hook called once when a voicemail left on this call can be played.

        `announce` says whether people are told, on screen and by email.
        """

    def _get_voicemail_widget(self):
        proxy_recordings = self.env['connect.settings'].sudo().get_param('proxy_recordings')
        for rec in self:
            media_url = rec._get_voicemail_src(proxy_recordings)
            if media_url:
                rec.voicemail_widget = audio_player(media_url)
            else:
                rec.voicemail_widget = ''

    def _get_voicemail_src(self, proxy_recordings):
        """Return the URL the voicemail player should point at, '' if none.

        Runs while rendering, so it must not call provider APIs. Seam:
        providers with short-lived links (connect_telnyx) always return the
        proxy route, which fetches a fresh link on playback.
        """
        self.ensure_one()
        if not self.voicemail_url:
            return ''
        if self.voicemail_recording_id:
            return '/connect/voicemail/{}'.format(self.id)
        if self.voicemail_url.startswith('/'):
            return self.voicemail_url
        if proxy_recordings or self._voicemail_audio_kept():
            return '/connect/voicemail/{}'.format(self.id)
        return self.voicemail_url

    def _voicemail_audio_kept(self):
        """True when we hold this voicemail's audio, so it is played from here."""
        self.ensure_one()
        return False

    def _kept_voicemail_audio(self):
        """The audio of this voicemail that we hold, or None. Audio modules override this."""
        self.ensure_one()
        return None

    def _get_voicemail_download_url(self):
        """Return the provider URL to download the voicemail from now.

        Called only by the proxy route on playback. Seam: see
        connect.recording._get_media_download_url().
        """
        self.ensure_one()
        return self.voicemail_url

    @api.depends('voicemail_url')
    def _get_voicemail_icon(self):
        for rec in self:
            if rec.voicemail_url:
                rec.voicemail_icon = '<span class="fa fa-envelope-o"/>'
            else:
                rec.voicemail_icon = ''

    @api.depends('duration')
    def _compute_average_seconds(self):
        for call in self:
            call.average_seconds = call.duration or 0

    @api.depends('duration')
    def _get_duration_human(self):
        for record in self:
            if record.duration is not None:
                minutes = record.duration // 60
                seconds = record.duration % 60
                record.duration_human = '{:02}:{:02}'.format(minutes, seconds)
                record.duration_minutes = record.duration / 60.0
            else:
                record.duration_minutes = 0
                record.duration_human = "00:00"

    @api.model_create_multi
    def create(self, vals_list):
        tool_id = self.env.context.get('connect_tool_id')
        if tool_id:
            vals_list = [
                vals if vals.get('tool_id') else {**vals, 'tool_id': tool_id}
                for vals in vals_list
            ]
        # A normal user's defaults cannot backdate events in reports.
        if not self.env.su:
            vals_list = [dict(vals, started_at=self.env.cr.now()) for vals in vals_list]
        vals_list = [self._guard_card_text(vals, 'connect.call create') for vals in vals_list]
        return super().create(vals_list)

    @api.depends('routing_company_id', 'partner.company_id', 'caller_user', 'answered_user')
    def _compute_call_company(self):
        for call in self:
            call.company_id = (call.routing_company_id or call.partner.company_id
                               or call.caller_user.company_id or call.answered_user.company_id)

    def write(self, vals):
        if 'started_at' in vals and not self.env.su:
            raise AccessError('Only the call event handler can set the start time.')
        result = super().write(self._guard_card_text(vals, 'connect.call write'))
        if {'routing_company_id', 'partner', 'caller_user', 'answered_user'} & vals.keys():
            # Linked channels and recordings inherit the call's company.
            invalidate_read_access(self.env, 'connect.call', 'connect.channel', 'connect.recording')
        return result

    @api.model
    def _guard_card_text(self, vals, writer):
        """Mask card data and remember that the voicemail audio holds it."""
        vals, hits = self.env['connect.recording']._mask_card_fields(vals, writer)
        if 'voicemail_transcript' in hits:
            vals = dict(vals, voicemail_card_data=True)
        return vals

    @api.model
    def process_call_event(self, channel, error_data=None, *, started_at=None):
        """Process call event after channel has been created/updated.

        Provider modules call this after process_channel_event() to create
        or update the call record from channel data.

        Args:
            channel: connect.channel record
            error_data: optional dict with 'error_code', 'error_message'
            started_at: optional naive UTC start time for a new conversation

        Returns:
            call id or False
        """
        self = self.sudo()

        if not channel:
            logger.error('No channel passed to process_call_event!')
            return False

        reload_view = False
        if not channel.parent_channel and not channel.call:
            # First leg: create a new call
            direction = self._determine_direction(channel)
            call = self.with_context(tracking_disable=True).create({
                'started_at': started_at or self.env.cr.now(),
                'partner': channel.partner.id,
                'called': channel.called_number,
                'caller': channel.caller_number,
                'status': channel.status,
                'caller_pbx_user': channel.caller_pbx_user.id,
                'caller_user': channel.caller_user.id,
                'direction': direction,
                'call_type': channel.call_type or 'phone',
            })
            channel.call = call
            reload_view = True
        elif channel.parent_channel and channel.parent_channel.call:
            # Secondary leg: assign call from parent
            channel.call = channel.parent_channel.call
            # Detect internal calls
            if ((channel.caller_pbx_user
                    and channel.parent_channel.called_pbx_user)
                    or (channel.called_pbx_user
                        and channel.parent_channel.caller_pbx_user)):
                channel.call.direction = 'internal'

        if not channel.call:
            logger.warning('Channel %s has no associated call.', channel.id)
            return False

        # A later canceled sibling must not hide a successful ring-group leg.
        # The inbound parent can complete even when nobody answered.
        history = channel.call.channels.sorted(key='id', reverse=True)
        # A child can arrive before the first parent event. Database order
        # alone does not identify the channel that measures the conversation.
        root = history.filtered(lambda leg: not leg.parent_channel)[-1:] or history[-1:]
        # A late progress event belongs in channel history, but cannot make
        # an already disconnected bridge live again.
        legs = history.filtered(lambda leg: not leg.parent_channel
                                or leg.status in CALL_END_STATUSES
                                or leg.parent_channel.status not in CALL_END_STATUSES)
        answered = legs.filtered(
            lambda leg: leg.status == 'completed' and leg.parent_channel)[:1]
        # A parallel device can decline or time out during a live conversation.
        # An active parent alone can mean an IVR has answered the call.
        connected = legs.filtered(
            lambda leg: leg.status == 'in-progress' and leg.parent_channel)[:1]
        ringing = legs.filtered(lambda leg: leg.parent_channel and leg.status in ('initiated', 'ringing'))[:1]
        outcome = connected or answered or ringing or legs[:1] or root
        channel.call.status = outcome.status
        channel.call.duration = root.duration

        # Set called from 2nd leg for click2call external calls
        if (channel.parent_channel
                and channel.parent_channel.technical_direction == 'outbound-api'):
            channel.call.called = channel.called_number

        # Add called users (avoid duplicates)
        if (channel.called_user
                and channel.called_user not in channel.call.called_users):
            channel.call.called_users = [(4, channel.called_user.id)]
        if (channel.called_pbx_user
                and channel.called_pbx_user not in channel.call.called_pbx_users):
            channel.call.called_pbx_users = [(4, channel.called_pbx_user.id)]

        # Set the answered user on completed calls
        if channel.call.status == 'completed':
            answered_pbx_user = outcome.called_pbx_user
            if answered_pbx_user:
                channel.call.answered_pbx_user = answered_pbx_user
                # The PBX user may have been reassigned while this call was live.
                channel.call.answered_user = outcome._answering_user()

        # Copy partner from child channel if missing on call
        if not channel.call.partner and channel.partner:
            channel.call.partner = channel.partner

        # Handle errors
        if error_data:
            reload_view = reload_view or not channel.call.has_error
            channel.call.update({
                'has_error': True,
                'error_code': error_data.get('error_code'),
                'error_message': error_data.get('error_message'),
            })

        # Link an outgoing click-to-call to the record it was started from,
        # before the call is registered in any chatter.
        try:
            channel.call._assign_originate_origin()
        except Exception as error:
            reraise_if_concurrency_retry(error)
            logger.exception('Cannot assign the click-to-call origin')

        ready = root._ready_for_registration()
        if ready:
            channel.call.sudo()._match_call_records()

        # Register call when ALL channels have ended
        if ready and channel.status in CALL_END_STATUSES:
            all_ended = all(
                ch.status in CALL_END_STATUSES
                for ch in channel.call.channels
            )
            if all_ended:
                self.register_call(channel, {})
                reload_view = True

        # Only the call appearing, settling and first erroring render
        # differently in the list; every other leg event is churn.
        if reload_view:
            self.env['connect.settings'].connect_reload_view('connect.call')

        return channel.call.id

    def _determine_direction(self, channel):
        """Determine call direction from channel metadata."""
        if channel.technical_direction == 'outbound-api':
            return 'outgoing'
        elif channel.technical_direction == 'inbound' and channel.caller_pbx_user:
            return 'outgoing'
        elif channel.technical_direction == 'inbound' and not channel.caller_pbx_user:
            return 'incoming'
        return 'outgoing'

    # Ringing / initiated with no terminal webhook after this age are dead.
    _STALE_EARLY_HOURS = 1
    # in-progress past this age never received a completed callback.
    _STALE_IN_PROGRESS_HOURS = 12

    @api.model
    def _cron_reconcile_stale_calls(self):
        """Age out connect.call rows whose terminal webhook never arrived.

        The active-calls popup domains status = 'in-progress'. Rows stuck
        there (and the wider initiated/ringing leak) accumulate forever
        without a sweep. Distinct from enqueue's idle-session closer, which
        only covers chat/sms/email conversations.
        """
        now = fields.Datetime.now()
        early = self.search([
            ('status', 'in', ('initiated', 'ringing', 'queued')),
            ('write_date', '<', now - timedelta(hours=self._STALE_EARLY_HOURS)),
        ])
        in_progress = self.search([
            ('status', '=', 'in-progress'),
            ('write_date', '<', now - timedelta(hours=self._STALE_IN_PROGRESS_HOURS)),
        ])
        stale = early | in_progress
        if not stale:
            return 0
        stale.write({
            'status': 'failed',
            'has_error': True,
            'error_code': 'stale_no_terminal',
            'error_message': 'Aged out: no terminal webhook received.',
        })
        open_channels = self.env['connect.channel'].search([
            ('call', 'in', stale.ids),
            ('status', 'not in', CALL_END_STATUSES),
        ])
        if open_channels:
            open_channels.write({'status': 'failed'})
        logger.warning(
            'reconciled %s stale non-terminal call(s) (%s channels)',
            len(stale), len(open_channels),
        )
        return len(stale)

    def register_call(self, channel, params):
        try:
            notify_users = []
            message = [channel.call.status.capitalize(), channel.call.direction,
                       'call at {} UTC, '.format(fields.Datetime.to_string(channel.call.started_at))]
            if channel.call.caller_user:
                message.append('caller: {}, '.format(channel.call.caller_user.name))
            if channel.call.duration:
                message.append('duration: {}, '.format(channel.call.duration_human))
            if channel.call.answered_user:
                message.append('answered by: {}, '.format(channel.call.answered_user.name))
            if channel.call.called_users:
                message.append('dialed users: {}, '.format(', '.join(k.name for k in channel.call.called_users)))
                for user in channel.call.called_users:
                    # A dialed res.users may have no linked connect.user;
                    # slice to [:1] so an empty recordset reads as False
                    # instead of raising IndexError and aborting the whole
                    # chatter + missed-call notification block.
                    if user.connect_user[:1].missed_calls_notify:
                        notify_users.append(user)
            if channel.call.partner:
                message.insert(3, 'partner: {}, '.format(channel.call.partner.name))
            records = channel.call._get_registration_records()
            if records:
                final_message = ' '.join(message)
                if final_message.endswith(', '):
                    final_message = final_message[:-2] + '.'
                for record in records:
                    channel.call.register_call_post_message(
                        record, body=final_message, subtype_xmlid='mail.mt_note')
            statuses = ['completed']
            if channel.call.direction == 'incoming' and channel.call.status not in statuses and notify_users:
                debug(self, 'Missed call notification to users: {}'.format(notify_users))
                final_message = ' '.join(message)
                if final_message.endswith(', '):
                    final_message = final_message[:-2] + '.'
                channel.call.register_call_post_message(
                    channel.call,
                    subtype_xmlid='mail.mt_comment',
                    subject=channel.call.name,
                    body=final_message,
                    partner_ids=[k.partner_id.id for k in notify_users]
                )
        except Exception as error:
            reraise_if_concurrency_retry(error)
            # logger.exception already attaches the traceback; passing the
            # exception as a % arg to a placeholder-free string raised a
            # logging error and hid the real one.
            logger.exception('Register call error')

    def register_call_post_message(self, obj, **kwargs):
        try:
            obj.with_user(SUPERUSER_ID).with_context(mail_create_nosubscribe=False).message_post(**kwargs)
        except Exception as error:
            reraise_if_concurrency_retry(error)
            logger.exception('Register call error: ')

    def register_summary_to_rec(self, rec, summary):
        try:
            rec.with_user(SUPERUSER_ID).message_post(body=summary)
        except Exception as e:
            reraise_if_concurrency_retry(e)
            logger.error('Cannot register summary: %s', e)

    @api.constrains('summary')
    def register_call_summary(self):
        """Post the summary to every registration record (origin, partner,
        bridge records and their contacts), once per record."""
        register_summary = self.env['connect.settings'].sudo().get_param('register_summary')
        if not register_summary:
            return
        reload_models = set()
        for rec in self:
            if not rec.summary:
                continue
            for record in rec._get_registration_records():
                self.register_summary_to_rec(record, rec.summary)
                reload_models.add(record._name)
        for model in reload_models:
            self.env['connect.settings'].connect_reload_view(model)

    can_open_partner = fields.Boolean(compute='_compute_can_open_partner',
        help='Whether the current user can review the linked contact.')

    @api.depends('partner')
    @api.depends_context('uid')
    def _compute_can_open_partner(self):
        for call in self:
            call.can_open_partner = bool(call.partner and call.partner.has_access('read'))

    def _action_open_review_record(self, record):
        """Review the exact relation under the caller's access and record rules."""
        self.ensure_one()
        self.check_access('read')
        if not record:
            return False
        record.ensure_one()
        record.check_access('read')
        return {
            'type': 'ir.actions.act_window',
            'name': record.display_name,
            'res_model': record._name,
            'res_id': record.id,
            'view_mode': 'form',
            'target': 'current',
        }

    def action_open_partner(self):
        self.ensure_one()
        return self._action_open_review_record(self.partner)

    def create_partner_button(self):
        self.ensure_one()
        name_number = self.caller if self.direction == 'incoming' else self.called
        context = {
            'connect_call_id': self.id,
            'default_phone': name_number,
        }
        if not self.partner:
            partner = self.env['res.partner'].get_partner_by_number(name_number)
            if partner:
                self.sudo().partner = partner
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'res.partner',
            'res_id': self.partner.id,
            'name': self.partner.name if self.partner else 'New Partner',
            'view_mode': 'form',
            'target': 'current',
            'context': context,
        }

    def transfer_button(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'connect.transfer_wizard',
            'view_mode': 'form',
            'target': 'new',
            'name': 'Transfer Wizard'
        }

    def redial(self):
        self.ensure_one()
        # Return the provider result: URL-based providers (3CX) hand back
        # an ir.actions.act_url that the web client must execute; other
        # providers return a plain truthy value, which buttons ignore.
        return self.env['connect.settings'].originate_call(
            number=self.called if self.direction == 'outgoing' else self.caller,
        )

    @api.model
    def get_widget_calls(self, domain, limit=None, offset=0, order='started_at desc, id desc', fields=[]):
        calls = self.search(domain, offset, limit, order)
        payload = []
        read_fields = self.get_widget_fields()
        if isinstance(fields, list):
            read_fields.extend(fields)
        for call in calls:
            call_data = call.read(read_fields)[0]
            if call.called_users:
                # Widgets expect a single [id, name] pair for direction and redial.
                recipient = self.env.user if self.env.user in call.called_users else call.called_users[:1]
                call_data['called_users'] = [recipient.id, recipient.name]
            payload.append(call_data)
        return payload

    def get_widget_fields(self):
        return [
            "id",
            "called",
            "caller",
            "caller_user",
            "called_users",
            "partner",
            "create_date",
            "started_at",
            "direction",
            "line_key",
            "line_label",
        ]
