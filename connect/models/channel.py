import logging
import re
from odoo import fields, models, api, release
from odoo.exceptions import AccessError, UserError
from odoo.addons.connect.tools.carrier_contract import method_name, step_names
from .settings import debug

logger = logging.getLogger(__name__)

CALL_END_STATUSES = ('completed', 'busy', 'failed', 'no-answer', 'canceled')


SOFTPHONE_RECORDING_CAPABILITIES = step_names('softphone', group='record')
SOFTPHONE_RECORDING_OFF = 'Recording from the phone is turned off for this company.'


class Channel(models.Model):
    _name = 'connect.channel'
    _description = 'Channel'
    _inherit = 'mail.thread'
    _rec_name = 'id'
    _order = 'id desc'

    sid = fields.Char('SID', readonly=True, index=True)
    call = fields.Many2one('connect.call', ondelete='cascade')
    company_id = fields.Many2one('res.company', compute='_compute_channel_company',
                                 store=True, index=True, compute_sudo=True,
                                 help="Company the leg belongs to: its call's, else the contact's, "
                                      "else the company of the user who placed or took it.")
    parent_channel = fields.Many2one('connect.channel', ondelete='cascade', tracking=True)
    parent_sid = fields.Char('Parent SID', tracking=True, readonly=True)
    partner = fields.Many2one('res.partner', ondelete='set null', tracking=True)
    called = fields.Char(tracking=True)
    to = fields.Char(tracking=True)
    technical_direction = fields.Char(tracking=True, string='Direction')
    status = fields.Char(tracking=True)
    duration = fields.Integer(string='Seconds', tracking=True)
    duration_minutes = fields.Float(string='Minutes', tracking=True)
    duration_billing = fields.Integer(string='Bill Minutes', tracking=True)
    duration_human = fields.Char(compute='_get_duration_human', string='Duration', store=True, tracking=True)
    caller = fields.Char(tracking=True)
    call_type = fields.Selection([
        ('phone', 'Phone'),
        ('whatsapp', 'WhatsApp')
    ], default='phone', index=True, tracking=True)
    caller_pbx_user = fields.Many2one('connect.user', ondelete='set null', string='Caller PBX User', tracking=True)
    called_pbx_user = fields.Many2one('connect.user', ondelete='set null', string='Called PBX User', tracking=True)
    caller_user = fields.Many2one('res.users', string='Caller User', tracking=True)
    called_user = fields.Many2one('res.users', string='Called User', tracking=True)
    caller_number = fields.Char(compute='_get_channel_numbers', store=True, index=True)
    called_number = fields.Char(compute='_get_channel_numbers', store=True, index=True)
    recording_state = fields.Selection([
        ('off', 'Off'),
        ('on', 'On'),
        ('paused', 'Paused'),
        ('stopped', 'Stopped'),
        ('starting', 'Starting'),
        ('stopping', 'Stopping'),
        ('pausing', 'Pausing'),
        ('resuming', 'Resuming'),
        ('error', 'Error'),
    ], default='off', copy=False, tracking=True)
    recording_control_ref = fields.Char(copy=False, readonly=True)
    recording_control_path = fields.Char(copy=False, readonly=True)
    recording_control_error = fields.Char(copy=False, readonly=True)

    def _live_media_twiml(self, response, direction):
        """Hook for live media on a human call the dialer's browser client takes part in.

        A provider renderer calls it immediately before it appends the call's
        ``<Dial>``. ``response`` is the VoiceResponse being built and
        ``direction`` is 'inbound' or 'outbound'. ``self`` is the leg's channel
        and may be empty when the leg has none yet. An override appends what it
        needs to ``response``; this one adds nothing.

        The same leg can reach this hook more than once (a browser client
        rung per user, a forwarded leg routed again), so an override appends
        at most one stream per leg.
        """
        return None

    @api.depends('caller', 'called')
    def _get_channel_numbers(self):
        re_number_domain = re.compile(
            r'^(?:(?:sip|client):)?([^@]+)@(.+)$')
        re_client_number = re.compile(r'^client:(\d{8})$')
        re_number = re.compile(r'^(\+?[0-9]+)$')
        re_whatsapp = re.compile(r'^whatsapp:(\+?[0-9]+)$')

        def _get_number(callinfo):
            if not isinstance(callinfo, str):
                return ''
            if re_number.search(callinfo):
                return callinfo
            elif re_whatsapp.search(callinfo):
                return re_whatsapp.search(callinfo).group(1)
            elif re_number_domain.search(callinfo):
                user_or_number = re_number_domain.search(callinfo).group(1)
                user = self.env['connect.user'].get_user_by_uri(callinfo)
                if user:
                    return user.get_pbx_number() or user_or_number
                else:
                    return user_or_number
            elif re_client_number.search(callinfo):
                return re_client_number.search(callinfo).group(1)
            else:
                return ''

        for rec in self:
            rec.caller_number = _get_number(rec.caller)
            rec.called_number = _get_number(rec.called)

    @api.depends('call.company_id', 'partner.company_id', 'caller_user', 'called_user')
    def _compute_channel_company(self):
        for leg in self:
            leg.company_id = (leg.call.company_id or leg.partner.company_id
                              or leg.caller_user.company_id or leg.called_user.company_id)

    @api.model
    def process_channel_event(self, params):
        """Process a channel event from any provider.

        Provider modules map their webhook data to a generic dict and call this.

        Args:
            params: dict with keys:
                sid (str): Provider channel identifier (required)
                caller (str): Caller number or URI
                called (str): Called number or URI
                to (str): Original To field (optional)
                technical_direction (str): 'inbound', 'outbound-api', 'outbound-dial'
                status (str): Channel status
                duration (int): Duration in seconds
                call_type (str): 'phone' or 'whatsapp' (default: 'phone')
                parent_sid (str): Parent channel SID (optional)
                caller_pbx_user_id (int): Direct connect.user ID (optional, skips URI lookup)
                called_pbx_user_id (int): Direct connect.user ID (optional, skips URI lookup)

        Returns:
            connect.channel record
        """
        self = self.sudo()

        channel = self.search([('sid', '=', params['sid'])], limit=1, order='id asc')
        if channel:
            # Update existing channel
            data = {
                'called': params.get('called'),
                'to': params.get('to'),
                'technical_direction': params.get('technical_direction'),
                'status': params.get('status'),
                'duration': int(params.get('duration', 0)),
                'caller': params.get('caller'),
                'call_type': params.get('call_type', 'phone'),
            }
            # A report that names no number does not erase the known one.
            for party in ('caller', 'called'):
                if not data[party]:
                    del data[party]
            # Click-to-call stores the real destination on the channel it
            # creates, then the first status event for that same leg reports
            # the transport-level target -- the agent's client:/sip: URI --
            # as Called, and the ledger ends up showing the agent's own
            # extension instead of the number that was dialed. The URI is
            # already preserved in "to", so keep the dialed destination.
            new_called = params.get('called')
            if (channel.called
                    and not channel.called.startswith(('client:', 'sip:'))
                    and isinstance(new_called, str)
                    and new_called.startswith(('client:', 'sip:'))):
                del data['called']
            # Same asymmetry for the call type. A WhatsApp click-to-call
            # rings the agent over ordinary voice -- the outer leg must not
            # carry a "whatsapp:" identity, or Twilio ends the call before
            # the WhatsApp verb runs -- so its status events describe a
            # plain phone leg. The originator is the only party that knows
            # better, so let it win: an upgrade to whatsapp still applies,
            # a downgrade back to phone does not.
            if (channel.call_type == 'whatsapp'
                    and data.get('call_type') != 'whatsapp'):
                del data['call_type']
            # Link parent if not yet linked
            if not channel.parent_channel:
                parent_sid = channel.parent_sid or params.get('parent_sid')
                if parent_sid:
                    parent_channel = self.search([('sid', '=', parent_sid)], limit=1, order='id asc')
                    if parent_channel:
                        data['parent_channel'] = parent_channel.id
            channel.write(data)
            debug(self, 'Channel %s updated.' % channel.id)
        else:
            # Create new channel
            data = {
                'sid': params['sid'],
                'called': params.get('called'),
                'to': params.get('to'),
                'technical_direction': params.get('technical_direction'),
                'status': params.get('status'),
                'duration': int(params.get('duration', 0)),
                'caller': params.get('caller'),
                'call_type': params.get('call_type', 'phone'),
            }
            # Link parent
            parent_sid = params.get('parent_sid')
            if parent_sid:
                data['parent_sid'] = parent_sid
                parent_channel = self.search([('sid', '=', parent_sid)], limit=1, order='id asc')
                if parent_channel:
                    data['parent_channel'] = parent_channel.id

            # Find caller PBX user
            caller_pbx_user = None
            called_pbx_user = None

            if params.get('caller_pbx_user_id'):
                caller_pbx_user = self.env['connect.user'].browse(
                    params['caller_pbx_user_id'])
            elif params.get('caller') and params.get('resolve_pbx_users', True):
                caller_pbx_user = self.env['connect.user'].get_user_by_uri(
                    params['caller'])

            if caller_pbx_user:
                data['caller_pbx_user'] = caller_pbx_user.id
                if caller_pbx_user.user:
                    data['caller_user'] = caller_pbx_user.user.id

            # Find called PBX user
            if params.get('called_pbx_user_id'):
                called_pbx_user = self.env['connect.user'].browse(
                    params['called_pbx_user_id'])
            elif params.get('called') and params.get('resolve_pbx_users', True):
                called_pbx_user = self.env['connect.user'].get_user_by_uri(
                    params['called'])

            if called_pbx_user:
                data['called_pbx_user'] = called_pbx_user.id
                if called_pbx_user.user:
                    data['called_user'] = called_pbx_user.user.id

            # Find partner
            partner = self._find_partner(
                caller_pbx_user, called_pbx_user,
                params.get('caller'), params.get('called'),
                params.get('technical_direction')
            )
            if partner:
                data['partner'] = partner.id

            channel = self.with_context(tracking_disable=True).create(data)
            debug(self, 'Channel %s created.' % channel.id)

        return channel

    def _answering_user(self):
        """Prefer the captured account. Some providers only supply a PBX user."""
        self.ensure_one()
        return self.called_user or self.called_pbx_user.user

    def _ready_for_registration(self):
        """A provider can defer business actions until a root's parties are known."""
        self.ensure_one()
        return True

    def _find_partner(self, caller_pbx_user, called_pbx_user, caller, called, direction):
        """Determine which number is external and find the partner."""
        Partner = self.env['res.partner']

        if caller_pbx_user and called:
            debug(self, 'Setting partner by called number (caller is PBX user).')
            return Partner.get_partner_by_number(called)
        elif called_pbx_user and caller:
            debug(self, 'Setting partner by caller number (called is PBX user).')
            return Partner.get_partner_by_number(caller)
        elif direction == 'outbound-dial' and called:
            debug(self, 'Setting partner for outbound dial by called.')
            return Partner.get_partner_by_number(called)
        elif direction == 'inbound' and caller:
            debug(self, 'Incoming call. Get the partner from caller number.')
            return Partner.get_partner_by_number(caller)
        else:
            debug(self, 'Not setting channel partner without channel users.')
        return self.env['res.partner']

    def _softphone_recording_payload(self, supported=True):
        self.ensure_one()
        return {
            'supported': supported,
            'state': self.recording_state or 'off',
            'recording_ref': self.recording_control_ref or '',
            'recording_path': self.recording_control_path or '',
            'error': self.recording_control_error or '',
            'channel_sid': self.sid or '',
        }

    @api.model
    def _softphone_recording_unsupported(self):
        return {
            'supported': False,
            'state': 'unsupported',
            'recording_ref': '',
            'recording_path': '',
            'error': 'Recording control is not supported for this provider.',
            'channel_sid': '',
        }

    @api.model
    def _softphone_recording_channel(self, payload):
        payload = payload or {}
        channel_sid = payload.get('channel_sid') or payload.get('call_sid')
        if not channel_sid:
            raise UserError('Missing active call identifier.')
        request_user = self.env.user
        channel = self.sudo().search([('sid', '=', channel_sid)], limit=1)
        if not channel:
            raise UserError('Active call was not found.')
        channel._check_softphone_recording_access(request_user)
        return channel

    def _softphone_other_leg(self):
        """The other party's live leg on this softphone leg's call, or an empty recordset.

        Our parent when it is live (we were dialled), else our one live child (we dialled),
        else the one live sibling on the call.
        """
        self.ensure_one()

        def live(legs):
            return legs.filtered(lambda c: c.sid and c.status not in CALL_END_STATUSES)

        Channel = self.sudo()
        parent = self.parent_channel or (self.parent_sid and Channel.search(
            [('sid', '=', self.parent_sid)], order='id desc', limit=1))
        if parent and live(parent):
            return parent
        children = live(Channel.search([('parent_channel', '=', self.id)]))
        if len(children) == 1:
            return children
        siblings = live(self.call.channels - self) if self.call else Channel.browse()
        return siblings if len(siblings) == 1 else Channel.browse()

    def _softphone_other_leg_ref(self, provider):
        """The carrier reference of the leg to move: the other party on this call.

        A provider with `_softphone_other_leg_ref_<provider>(leg)` checks the
        ledger leg and asks its carrier when the ledger cannot name one.
        """
        self.ensure_one()
        leg = self._softphone_other_leg()
        ask = self._softphone_step('other_leg_ref', provider)
        if ask:
            return ask(leg)
        if not leg:
            raise UserError('There is no single other party on this call.')
        return leg.sid

    def _check_softphone_recording_access(self, user=None):
        self.ensure_one()
        user = user or self.env.user
        if user.has_group('connect.group_admin'):
            return True
        user_ids = set()
        for field_name in ['caller_user', 'called_user']:
            rec = self[field_name]
            if rec:
                user_ids.add(rec.id)
        if self.call:
            for field_name in ['caller_user', 'answered_user']:
                rec = self.call[field_name]
                if rec:
                    user_ids.add(rec.id)
            user_ids.update(self.call.called_users.ids)
        if user.id in user_ids:
            return True
        raise AccessError('You can control only your own calls.')

    def _check_softphone_recording_active(self):
        self.ensure_one()
        if self.status in CALL_END_STATUSES:
            raise UserError('Recording can be controlled only during an active call.')
        return True

    @api.model
    def _softphone_recording_allowed(self):
        """Whether this company has turned on recording from the phone panel.

        This covers only what a person presses. Automatic recording has its own
        settings and does not pass through here.
        """
        return bool(self.env.company.sudo().connect_panel_recording)

    @api.model
    def _softphone_step(self, name, provider):
        """The method by which `provider` takes softphone step `name`, or None."""
        return getattr(self, method_name(name, provider), None)

    @api.model
    def _dispatch_softphone_recording(self, payload, step):
        payload = payload or {}
        provider = payload.get('provider')
        if not provider:
            raise UserError('Missing recording provider.')
        # Pause and stop still pass, so turning the setting off during a call
        # cannot leave a person unable to end a recording.
        if not self._softphone_recording_allowed():
            if step in ('recording_start', 'recording_resume'):
                raise UserError(SOFTPHONE_RECORDING_OFF)
            if step == 'recording_state':
                return dict(
                    self._softphone_recording_unsupported(),
                    state='off', error=SOFTPHONE_RECORDING_OFF)
        control = self._softphone_step(step, provider)
        return control(payload) if control else self._softphone_recording_unsupported()

    # ------------------------------------------------------------------
    # Blind transfer
    # ------------------------------------------------------------------

    @api.model
    def forward_softphone_call(self, payload):
        """Send the other party on this call to `number` and drop out of it.

        Blind transfer: the caller is handed over immediately, with no
        announcement, which is what the softphone's forward picker offers.
        Provider-dispatched exactly like the recording controls above -- core
        owns the contract and the access checks, the provider module owns the
        mechanics of moving a live leg.
        """
        payload = payload or {}
        provider = payload.get('provider')
        if not provider:
            raise UserError('Missing telephony provider.')
        forward = self._softphone_step('forward', provider)
        if not forward:
            raise UserError(
                'Forwarding a call is not supported by this provider.')
        return forward(payload)

    # ------------------------------------------------------------------
    # Hold, attended transfer, add participant
    # ------------------------------------------------------------------
    # Same contract as forward_softphone_call: core owns the entry points,
    # each provider implements `_softphone_<action>_<provider>`. A provider
    # without the method refuses in words; the softphone hides the buttons
    # for such providers, so this is the backstop, not the UX.

    # Every key names the method `_softphone_<key>_<provider>`, so a recording
    # resume and a call resume cannot be taken for one another.
    SOFTPHONE_CAPABILITIES = step_names('softphone')

    @api.model
    def _dispatch_softphone_call_control(self, payload, step):
        payload = payload or {}
        provider = payload.get('provider')
        if not provider:
            raise UserError('Missing telephony provider.')
        control = self._softphone_step(step, provider)
        if not control:
            raise UserError(
                'Hold, attended transfer and adding a participant are not '
                'supported by this provider.')
        return control(payload)

    @api.model
    def hangup_softphone_call(self, payload):
        """End a server-originated call: {provider, call_ref, line_key}.

        Not a capability, because every provider that originates this way must
        have it. `_softphone_hangup_<provider>` checks whose call call_ref is.
        """
        payload = payload or {}
        provider = payload.get('provider')
        if not provider:
            raise UserError('Missing telephony provider.')
        hangup = self._softphone_step('hangup', provider)
        if not hangup:
            raise UserError('Hanging up a call is not supported by this provider.')
        return hangup(payload)

    @api.model
    def softphone_capabilities(self, provider):
        """What `provider` can do on a softphone call, as {action: bool}.

        Read from the methods it implements, then narrowed by the provider. It
        reaches the browser only on each line record from get_phone_lines.
        """
        caps = self._softphone_capabilities_narrow(provider, {
            step: bool(self._softphone_step(step, provider))
            for step in self.SOFTPHONE_CAPABILITIES
        })
        if not self._softphone_recording_allowed():
            caps.update(dict.fromkeys(SOFTPHONE_RECORDING_CAPABILITIES, False))
        return caps

    @api.model
    def _softphone_capabilities_narrow(self, provider, caps):
        """Override to turn off what `provider` implements but must not offer."""
        return caps

    @api.model
    def hold_softphone_call(self, payload):
        """Put the other party on this softphone's call on hold."""
        return self._dispatch_softphone_call_control(payload, 'hold')

    @api.model
    def resume_softphone_call(self, payload):
        """Take the other party off hold."""
        return self._dispatch_softphone_call_control(payload, 'resume')

    @api.model
    def attended_transfer_softphone_call(self, payload):
        """Attended transfer, one step at a time.

        `payload['step']` is `start` (hold the caller so the user can
        consult), `complete` (connect the caller to `payload['number']` and
        drop out) or `cancel` (take the caller off hold).
        """
        payload = payload or {}
        step = payload.get('step')
        if step not in ('start', 'complete', 'cancel'):
            raise UserError('Unknown attended transfer step.')
        return self._dispatch_softphone_call_control(
            payload, 'attended_{}'.format(step))

    @api.model
    def add_softphone_participant(self, payload):
        """Bring `payload['number']` into this softphone's call."""
        return self._dispatch_softphone_call_control(payload, 'add_participant')

    def _recording_was_stopped(self):
        self.ensure_one()
        if self.recording_state == 'stopped':
            return True
        return bool(self.env['connect.recording.mark'].sudo().search_count([
            ('channel', '=', self.id),
            ('kind', '=', 'stop'),
        ]))

    def _append_recording_mark(self, kind, provider_applied, note=''):
        """Record the moment, whether or not the provider honoured it."""
        self.ensure_one()
        now = fields.Datetime.now()
        anchor = self.create_date or now
        offset_ms = int((now - anchor).total_seconds() * 1000)
        if offset_ms < 0:
            offset_ms = 0
        self.env['connect.recording.mark'].sudo().create({
            'call': self.call.id,
            'channel': self.id,
            'kind': kind,
            'occurred_at': now,
            'offset_ms': offset_ms,
            'provider_applied': bool(provider_applied),
            'provider_note': (note or '')[:200],
        })
        state = {
            'start': 'on',
            'resume': 'on',
            'pause': 'paused',
            'stop': 'stopped',
        }[kind]
        self.sudo().write({
            'recording_state': state,
            'recording_control_error': False if provider_applied else (note or False),
        })
        if kind == 'stop':
            self.sudo().recording_control_ref = 'stopped'
        return self._softphone_recording_payload()

    @api.model
    def get_softphone_recording_state(self, payload):
        return self._dispatch_softphone_recording(payload, 'recording_state')

    @api.model
    def start_softphone_recording(self, payload):
        return self._dispatch_softphone_recording(payload, 'recording_start')

    @api.model
    def pause_softphone_recording(self, payload):
        return self._dispatch_softphone_recording(payload, 'recording_pause')

    @api.model
    def resume_softphone_recording(self, payload):
        return self._dispatch_softphone_recording(payload, 'recording_resume')

    @api.model
    def stop_softphone_recording(self, payload):
        return self._dispatch_softphone_recording(payload, 'recording_stop')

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
