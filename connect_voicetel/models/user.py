# -*- coding: utf-8 -*-
import logging
import re
import secrets
import string
import uuid

from voiceml.exceptions import ApiError, NotFoundError

from odoo import fields, models, api, release
from odoo.exceptions import ValidationError
if release.version_info[0] >= 19:
    from odoo.models import Constraint
from .voiceml_response import Dial, VoiceResponse

from odoo.addons.connect.models.settings import debug
from .settings import VOICETEL_WSS_PORT, format_connect_response
from .sdk_lists import sdk_list
from .voiceml import pretty_xml, render_template

logger = logging.getLogger(__name__)

RE_SIP_URI = re.compile(r'^(?:sips?:)?([^@]+)@([^;>?]+)')


def _credential_taken(error):
    """VoiceML answers a username already in the list with 409 / 21632."""
    return isinstance(error, ApiError) and (
        error.status_code == 409 or error.code == 21632)


class User(models.Model):
    _inherit = 'connect.user'

    # Not field-level required: with several telephony modules installed a
    # user may have no VoiceTel account at all. Username/domain become
    # mandatory only when the VoiceTel SIP phone is enabled.
    voicetel_username = fields.Char(string='VoiceTel Username')

    if release.version_info[0] >= 19:
        _voicetel_username_uniq = Constraint(
            'UNIQUE(voicetel_username)',
            'This VoiceTel username is already defined!')
    else:
        _sql_constraints = [
            ('voicetel_username_uniq', 'UNIQUE(voicetel_username)',
             'This VoiceTel username is already defined!'),
        ]

    @api.constrains('voicetel_username')
    def _check_voicetel_username(self):
        for rec in self:
            if rec.voicetel_username and not rec.voicetel_username.isalnum():
                raise ValidationError('VoiceTel username must be alphanumeric!')

    @api.constrains('voicetel_sip_enabled', 'voicetel_username', 'voicetel_domain')
    def _check_voicetel_account(self):
        for rec in self:
            if rec.voicetel_sip_enabled and not (
                    rec.voicetel_username and rec.voicetel_domain):
                raise ValidationError(
                    'Username and SIP domain are required to enable the '
                    'VoiceTel phone for user {}!'.format(rec.name))

    @api.model
    def _pbx_number_fields(self):
        return super()._pbx_number_fields() + ['voicetel_exten_number']

    originate_provider = fields.Selection(
        selection_add=[('voicetel', 'VoiceTel')],
        ondelete={'voicetel': 'set null'},
    )
    message_provider = fields.Selection(
        selection_add=[('voicetel', 'VoiceTel')],
        ondelete={'voicetel': 'set null'},
    )
    voicetel_exten = fields.Many2one(
        'connect.voicetel.exten', ondelete='set null', readonly=True,
        string='VoiceTel Extension')
    voicetel_exten_number = fields.Char(
        related='voicetel_exten.number', store=True,
        string='VoiceTel Extension Number')
    voicetel_outgoing_callerid = fields.Many2one(
        'connect.voicetel.outgoing_callerid', ondelete='set null',
        string='VoiceTel Outgoing CallerID')

    def create_voicetel_extension(self):
        self.ensure_one()
        return self.env['connect.voicetel.exten'].create_extension(
            self, 'connect.user', current_exten=self.voicetel_exten)

    def voicetel_caller_id(self):
        """Caller ID to present for calls this user places.

        The extension is the identity a colleague should see. Without one,
        fall back to a real number -- the user's own outgoing caller ID,
        else the default one -- and only then to the SIP identity: an empty
        caller ID makes the platform substitute a number of its own.
        """
        self.ensure_one()
        if self.voicetel_exten.number:
            return self.voicetel_exten.number
        callerid = self.voicetel_outgoing_callerid.number or self.env[
            'connect.voicetel.outgoing_callerid'
        ].sudo().search([('is_default', '=', True)], limit=1).number
        if not callerid and self.voicetel_username and self.voicetel_domain:
            callerid = self.voicetel_username
        logger.warning(
            'Exten not set for user %s, calling as %s',
            self.name, callerid or '(no caller ID)',
        )
        return callerid or ''

    def voicetel_pstn_caller_id(self):
        """Caller ID for a PSTN leg: the user's own outgoing caller ID,
        else the default one. Never an extension or SIP username."""
        self.ensure_one()
        return self.voicetel_outgoing_callerid.number or self.env[
            'connect.voicetel.outgoing_callerid'
        ].sudo().search([('is_default', '=', True)], limit=1).number or ''

    @api.model
    @api.private
    def get_user_by_uri(self, userinfo):
        """Lookup connect.user by its SIP address on a VoiceTel domain.

        Only a URI whose host is one of this module's SIP domains is matched
        here, so a Twilio or FreeSWITCH user with the same username is left
        to its own provider when several modules are installed.
        """
        if isinstance(userinfo, str) and userinfo:
            found = RE_SIP_URI.search(userinfo)
            if found:
                username, host = found.group(1), found.group(2).lower()
                domain = self.env['connect.voicetel.domain'].sudo().search(
                    [('domain_name', '=', host)], limit=1)
                user = self.env['connect.user'].sudo().search([
                    ('voicetel_username', '=', username),
                    ('voicetel_domain', '=', domain.id if domain else 0),
                ], limit=1)
                if user:
                    debug(self, 'Found user: {} by {}.'.format(user.name, userinfo))
                    return user
            elif userinfo.isalnum():
                # A bare username: the registrar reports the From user part
                # on calls placed from a registered device.
                user = self.env['connect.user'].sudo().search(
                    [('voicetel_username', '=', userinfo)], limit=1)
                if user:
                    return user
        return super().get_user_by_uri(userinfo)

    voicetel_sid = fields.Char('VoiceTel Credential SID', readonly=True)
    # Readable by Connect administrators only. The browser phone registers
    # with the SIP digest password, so it is not masked (ADR-066 decision
    # 5): get_client_token is the one RPC that hands it to the browser, and
    # only the calling user's own.
    voicetel_password = fields.Char(
        string='VoiceTel SIP Password',
        groups="connect.group_admin",
        exportable=False,
        help='SIP digest password the browser phone and desk phones register '
             'with. Connect administrators can read it; a person gets only '
             'their own, at sign-in.',
    )
    # set null, not cascade: deleting a domain must not delete the
    # connect.user rows (and with them every other provider's account).
    voicetel_domain = fields.Many2one(
        'connect.voicetel.domain',
        string='VoiceTel SIP Domain',
        ondelete='set null',
    )

    @api.model
    def _voicetel_fill_default_domain(self, vals):
        """The first domain, for a user whose VoiceTel phone is turned on.

        No blanket default: a user of another provider gets no VoiceTel
        domain (and no credential) just by being created.
        """
        if vals.get('voicetel_domain') or not (
                vals.get('voicetel_sip_enabled') or vals.get('voicetel_phone_enabled')):
            return vals
        domain = self.env['connect.voicetel.domain'].sudo().search([], limit=1)
        if domain:
            vals = dict(vals, voicetel_domain=domain.id)
        return vals

    voicetel_sip_enabled = fields.Boolean('VoiceTel SIP Phone Enabled')
    voicetel_ring_timeout = fields.Integer(
        required=True, default=30, string='VoiceTel ring timeout'
    )
    # The browser phone registers with the same SIP credential as a desk
    # phone; this switch only decides whether the browser loads it.
    voicetel_phone_enabled = fields.Boolean('VoiceTel Browser Phone')
    voicetel_ring_volume = fields.Integer(default=100, string='Ring Volume')
    voicetel_mask_call_number = fields.Boolean(
        string='Mask Numbers',
        help='Mask the middle digits of phone numbers in the web phone.')
    voicetel_call_popup_is_enabled = fields.Boolean(
        string='Call Popup', default=True)
    voicetel_call_popup_is_sticky = fields.Boolean(string='Sticky Popup')
    voicetel_uri = fields.Char('VoiceTel SIP URI', compute='_get_voicetel_sip_uri')
    voicetel_application = fields.Many2one(
        'connect.voicetel.voiceml', string='VoiceML App')

    @api.depends('voicetel_username', 'voicetel_domain.domain_name')
    def _get_voicetel_sip_uri(self):
        for rec in self:
            if rec.voicetel_username and rec.voicetel_domain:
                rec.voicetel_uri = '{}@{}'.format(
                    rec.voicetel_username, rec.voicetel_domain.domain_name)
            else:
                rec.voicetel_uri = ''

    def _voicetel_create_sip_account(self, username, password, client=None):
        self.ensure_one()
        client = client or self.env['connect.settings'].get_voicetel_client()
        credentials = client.sip.credential_lists.credentials(
            self.voicetel_domain.cred_list_sid)
        try:
            credential = credentials.create(username=username, password=password)
        except ApiError as e:
            if not _credential_taken(e):
                raise ValidationError(format_connect_response(e))
            # The username already has a credential in this list: adopt
            # it, and make its password the one Odoo holds (the remote one
            # cannot be read, and the browser registers with Odoo's).
            sid = self._voicetel_import_existing_sip_credential(username, client)
            credentials.update(sid, password=password)
            debug(self, 'Adopted SIP credential {} ({}) and reset its password'.format(
                username, sid))
            return sid
        if not credential:
            raise ValidationError('Cannot create a SIP user!')
        return credential.sid

    def _voicetel_import_existing_sip_credential(self, username, client=None):
        """SID of the credential named ``username`` in the domain's list."""
        self.ensure_one()
        client = client or self.env['connect.settings'].get_voicetel_client()
        for credential in sdk_list(client.sip.credential_lists.credentials(
                self.voicetel_domain.cred_list_sid), 'credentials'):
            if credential.username == username:
                return credential.sid
        raise ValidationError(
            'SIP credential "{}" already exists but could not be found '
            'in the credential list'.format(username))

    def _voicetel_update_sip_password(self, password):
        self.ensure_one()
        if not self.voicetel_sid:
            logger.warning(
                'SIP account %s SID not set, not updating.', self.id
            )
            return
        try:
            client = self.env['connect.settings'].get_voicetel_client()
            client.sip.credential_lists.credentials(
                self.voicetel_domain.cred_list_sid
            ).update(self.voicetel_sid, password=password)
        except NotFoundError:
            debug(
                self,
                'SIP cred {} SID {} not found in VoiceML'.format(
                    self.voicetel_username, self.voicetel_sid
                ),
            )
            self.with_context(skip_voicetel_sync=True).voicetel_sid = (
                self._voicetel_create_sip_account(self.voicetel_username, password))
        except ApiError as e:
            raise ValidationError(format_connect_response(e))

    @api.private
    def voicetel_delete_sip_account(self):
        self.ensure_one()
        if not self.voicetel_sid:
            logger.warning(
                'Attempt to delete SIP account %s (%s) without SID!',
                self.id,
                self.name,
            )
            return
        try:
            client = self.env['connect.settings'].get_voicetel_client()
            client.sip.credential_lists.credentials(
                self.voicetel_domain.cred_list_sid
            ).delete(self.voicetel_sid)
            debug(
                self,
                'Deleted SIP account {}.'.format(self.voicetel_username),
            )
            return True
        except NotFoundError:
            logger.warning(
                'SIP account %s was not present in VoiceML.',
                self.voicetel_username,
            )
        except ApiError as e:
            raise ValidationError(format_connect_response(e))

    @staticmethod
    def generate_voicetel_password():
        """A strong SIP password from the secrets CSPRNG: 20 characters
        with at least one lowercase, one uppercase letter and one digit."""
        alphabet = string.ascii_letters + string.digits
        while True:
            password = ''.join(secrets.choice(alphabet) for _i in range(20))
            if (any(c.islower() for c in password)
                    and any(c.isupper() for c in password)
                    and any(c.isdigit() for c in password)):
                return password

    @api.model
    def get_client_token(self, nonce=False):
        """The sign-in for a VoiceTel line. Only the caller's own, ever.

        The browser registers over WSS to the tenant SIP domain with the same
        credential a desk phone uses. The line's provider stays on the line
        record, so the payload does not carry one.
        """
        if self._get_phone_provider() != 'voicetel':
            return super().get_client_token(nonce)
        return self._voicetel_client_token(nonce) or {'token': False}

    @api.model
    def _voicetel_client_token(self, nonce):
        user = self.env.user
        if not (user.has_group('connect.group_user') or user.has_group('connect.group_admin')):
            return False
        settings = self.env['connect.settings'].sudo()
        if not settings.get_param('voicetel_phone_enabled'):
            return False
        connect_user = self.sudo().search([('user', '=', user.id), ('active', '=', True)], limit=1)
        if not (connect_user.voicetel_phone_enabled
                and connect_user.voicetel_sip_enabled
                and connect_user.voicetel_username
                and connect_user.voicetel_password
                and connect_user.voicetel_domain.domain_name):
            return False
        domain_name = connect_user.voicetel_domain.domain_name
        # The same tab asks again with the same nonce, and its registration then
        # replaces its own. Two tabs keep two.
        instance_id = (uuid.uuid5(uuid.NAMESPACE_OID, 'connect_voicetel:%s:%s' % (user.id, nonce))
                       if nonce else uuid.uuid4())
        return {
            'username': connect_user.voicetel_username,
            'password': connect_user.voicetel_password,
            'sip_uri': '%s@%s' % (connect_user.voicetel_username, domain_name),
            'wss_server': 'wss://{}:{}'.format(domain_name, VOICETEL_WSS_PORT),
            'display_name': connect_user.voicetel_username,
            'instance_id': str(instance_id),
            'stun_server': settings.get_param('voicetel_stun_server') or '',
            # A click on a phone field calls from this browser, where the audio is.
            'first_callflow': 'client',
            'phone_ring_volume': connect_user.voicetel_ring_volume,
            'mask_call_number': connect_user.voicetel_mask_call_number,
            'call_popup_is_enabled': connect_user.voicetel_call_popup_is_enabled,
            'call_popup_is_sticky': connect_user.voicetel_call_popup_is_sticky,
            'record_calls': bool(connect_user.record_calls),
            'exten': connect_user.voicetel_exten_number or '',
            'outgoing_callerid': (
                connect_user.voicetel_outgoing_callerid.number
                or self.env['connect.voicetel.outgoing_callerid'].sudo()
                .search([('is_default', '=', True)], limit=1).number
                or ''
            ),
        }

    @api.model
    def _voicetel_sync_enabled(self):
        return bool(self.env['connect.settings'].sudo().get_param(
            'voicetel_auto_sync'))

    @api.model_create_multi
    def create(self, vals_list):
        vals_list = [self._voicetel_fill_default_domain(vals) for vals in vals_list]
        for vals in vals_list:
            if vals.get('voicetel_sip_enabled') and not vals.get('voicetel_password'):
                vals['voicetel_password'] = self.generate_voicetel_password()
        recs = super().create(vals_list)
        if self.env.context.get('no_voicetel_create'):
            return recs
        for rec in recs:
            if rec.voicetel_sip_enabled and rec.voicetel_password and \
                    self._voicetel_sync_enabled():
                rec.with_context(skip_voicetel_sync=True).voicetel_sid = (
                    rec._voicetel_create_sip_account(
                        username=rec.voicetel_username,
                        password=rec.voicetel_password,
                    )
                )
        return recs

    def write(self, vals):
        if self.env.context.get('skip_voicetel_sync'):
            return super().write(vals)
        if 'voicetel_username' in vals and any(
                rec.voicetel_sid and rec.voicetel_username
                and rec.voicetel_username != vals['voicetel_username']
                for rec in self):
            raise ValidationError(
                'The VoiceTel username cannot be changed while its SIP '
                'credential exists. Disable the SIP phone first!')
        if (vals.get('voicetel_sip_enabled') or vals.get('voicetel_phone_enabled')) \
                and 'voicetel_domain' not in vals:
            for rec in self.filtered(lambda r: not r.voicetel_domain):
                filled = self._voicetel_fill_default_domain(
                    dict(vals, voicetel_domain=False))
                if filled.get('voicetel_domain'):
                    super(User, rec).write({'voicetel_domain': filled['voicetel_domain']})
        res = super().write(vals)
        if not self._voicetel_sync_enabled():
            return res
        touches_credential = (
            'voicetel_password' in vals or 'voicetel_sip_enabled' in vals)
        if not touches_credential:
            return res
        for rec in self:
            if not rec.voicetel_sip_enabled:
                if 'voicetel_sip_enabled' in vals and rec.voicetel_sid:
                    rec.voicetel_delete_sip_account()
                    rec.with_context(skip_voicetel_sync=True).voicetel_sid = False
                continue
            if not rec.voicetel_password:
                rec.with_context(skip_voicetel_sync=True).voicetel_password = (
                    self.generate_voicetel_password())
            if rec.voicetel_sid:
                if 'voicetel_password' in vals:
                    rec._voicetel_update_sip_password(rec.voicetel_password)
            else:
                rec.with_context(skip_voicetel_sync=True).voicetel_sid = (
                    rec._voicetel_create_sip_account(
                        rec.voicetel_username, rec.voicetel_password))
        return res

    def unlink(self):
        # A failing VoiceTel API must not make a connect.user undeletable:
        # log it; the revoke ledger finds the orphan credential later.
        if self._voicetel_sync_enabled():
            for rec in self.filtered('voicetel_sid'):
                try:
                    rec.voicetel_delete_sip_account()
                except Exception:
                    logger.exception(
                        'Could not delete VoiceTel credential %s (%s); '
                        'deleting the user anyway', rec.voicetel_sid,
                        rec.voicetel_username)
        return super(User, self).unlink()

    @api.private
    def voicetel_render_sip(self, response, request, params):
        callerId = self._voicetel_get_caller_id(request, params)
        settings = self.env['connect.settings'].sudo()
        record_status_url = settings.voicetel_webhook_url(
            'voicetel/webhook/recordingstatus')
        status_url = settings.voicetel_webhook_url('voicetel/webhook/callstatus')
        dial_sip_kwargs = {
            'timeout': self.voicetel_ring_timeout,
            'callerId': callerId,
            'answerOnBridge': True,
            'action': (
                params.get('dial_action_url') or self._voicetel_get_dial_action_url()
            ),
        }
        if settings.calls_are_recorded(user=self):
            dial_sip_kwargs.update(
                {
                    'recordingStatusCallback': record_status_url,
                    'recordingStatusCallbackMethod': 'POST',
                    'record': 'record-from-answer-dual',
                }
            )
        dial_sip = Dial(**dial_sip_kwargs)
        dial_sip.sip(
            'sip:{}'.format(self.voicetel_uri),
            statusCallbackEvent='initiated answered completed',
            statusCallback=status_url,
        )
        response.append(dial_sip)

    def voicetel_render_voicemail_prompt(self):
        self.ensure_one()
        # Plain values only: a record in the template context would let
        # the prompt walk the ORM (user.env[...]) even in the sandbox.
        user = {
            'name': self.name or '',
            'exten': self.voicetel_exten_number or '',
        }
        return render_template(self.voicemail_prompt, {'user': user}, autoescape=False)

    def voicetel_get_greeting_message(self, response):
        self.ensure_one()
        response.say(
            self.greeting_message,
            language=self.language or 'en-US',
            voice=self.voice or 'Woman',
        )

    def voicetel_get_voicemail_prompt(self, response):
        self.ensure_one()
        voicemail_prompt = self.voicetel_render_voicemail_prompt()
        response.say(
            voicemail_prompt,
            language=self.language or 'en-US',
            voice=self.voice or 'Woman',
        )

    @api.private
    def voicetel_render_voicemail(self, response, request, params):
        voicemail_record_status_url = self.env[
            'connect.settings'].sudo().voicetel_webhook_url(
                'voicetel/webhook/vm_recordingstatus')
        self.voicetel_get_voicemail_prompt(response)
        response.record(
            maxLength=120,
            finishOnKey='#',
            playBeep=True,
            action=self.env['connect.settings'].sudo().voicetel_webhook_url(
                'voicetel/webhook/callaction'),
            method='POST',
            recordingStatusCallbackMethod='POST',
            recordingStatusCallback=voicemail_record_status_url,
        )

    @api.private
    def voicetel_render(self, request=None, params=None):
        self.ensure_one()
        request = dict(request or {})
        params = dict(params or {})
        channel = self.env['connect.channel'].search(
            [('sid', '=', request.get('CallSid'))], order='id desc'
        )
        call = channel.call
        response = VoiceResponse()
        if call:
            done_callflow_ids = (
                self.env['connect.voicetel.user_callflow_call']
                .sudo()
                .search([('call', '=', call.id)])
                .mapped('callflow')
                .mapped('id')
            )
            if not done_callflow_ids and self.greeting_message:
                self.voicetel_get_greeting_message(response)
            next_call_flow = (
                self.env['connect.voicetel.user_callflow']
                .sudo()
                .search(
                    [
                        ('user', '=', self.id),
                        ('id', 'not in', done_callflow_ids),
                    ],
                    order='prio',
                    limit=1,
                )
            )
            if next_call_flow:
                self.env['connect.voicetel.user_callflow_call'].sudo().create(
                    {
                        'call': call.id,
                        'callflow': next_call_flow.id,
                    }
                )
                getattr(self, next_call_flow.method)(
                    response, request, params
                )
                debug(self, pretty_xml(response.to_xml()))
                return response.to_xml()
            else:
                callflows = (
                    self.env['connect.voicetel.user_callflow_call']
                    .sudo()
                    .search([('call', '=', call.id)])
                )
                callflows.sudo().unlink()
                response.hangup()
                return response.to_xml()
        else:
            # No ledger call to walk against: the click-to-call originate path
            # builds the dialplan before the channel exists. Only the first
            # callflow can ever run from here -- every verb after a <Dial>
            # with an action URL is unreachable -- so render just that one
            # and carry the callflows already dialed in the action URL.
            done_ids = self._voicetel_parse_done_callflows(request)
            next_flow = (
                self.env['connect.voicetel.user_callflow']
                .sudo()
                .search(
                    [('user', '=', self.id), ('id', 'not in', done_ids)],
                    order='prio',
                    limit=1,
                )
            )
            if not next_flow:
                response.hangup()
                return response.to_xml()
            params['dial_action_url'] = self._voicetel_get_dial_action_url(
                done_ids + [next_flow.id]
            )
            getattr(self, next_flow.method)(response, request, params)
            debug(self, pretty_xml(response.to_xml()))
            return response.to_xml()

    def _voicetel_get_dial_action_url(self, done_callflows=None):
        """URL VoiceML requests when a <Dial> of this user's callflow ends.

        ``done_callflows`` carries the ids already dialed, so the walk can
        resume correctly even before the ledger call exists.
        """
        self.ensure_one()
        path = 'voicetel/webhook/connect.user/call_action/{}'.format(self.id)
        if done_callflows:
            path += '?done_callflows={}'.format(
                ','.join(str(flow_id) for flow_id in done_callflows)
            )
        return self.env['connect.settings'].sudo().voicetel_webhook_url(path)

    @api.model
    def _voicetel_parse_done_callflows(self, request):
        """Callflow ids the action URL reports as already dialed."""
        raw = str((request or {}).get('done_callflows') or '')
        return [
            int(chunk) for chunk in raw.split(',')
            if chunk.strip().isdigit()
        ]

    def _voicetel_get_caller_id(self, request, params):
        """callerId for a <Dial> to a user device, or None to omit it.

        VoiceTel drops a <Dial> whose callerId the account does not own:
        no child leg, no events, the call ends in 0 s. So an outside
        caller's number is kept only when it is one of the account's own
        numbers; otherwise the attribute is left out.
        """
        caller_user = self.env['connect.user'].get_user_by_uri(
            request.get('Caller')
        )
        if caller_user:
            return caller_user.voicetel_caller_id() or None
        return self._voicetel_owned_caller_id(request.get('Caller'))

    @api.model
    def _voicetel_owned_caller_id(self, number):
        """number when the VoiceTel account owns it, else None.

        Owned means a VoiceTel phone number of the account, or an
        outgoing caller ID that is a DID or has been validated.
        """
        digits = re.sub(r'\D', '', number or '')
        if not digits:
            return None
        owned = self.env['connect.voicetel.number'].sudo().search(
            []).mapped('phone_number')
        owned += self.env['connect.voicetel.outgoing_callerid'].sudo().search(
            ['|', ('callerid_type', '=', 'number'),
             ('status', '=', 'validated')]).mapped('number')
        if any(re.sub(r'\D', '', n or '') == digits for n in owned):
            return number
        return None

    def _voicetel_get_caller_name(self, request, params):
        caller_user = self.env['connect.user'].get_user_by_uri(
            request.get('Caller')
        )
        caller_name = params.get('CallerName', False)
        if caller_user:
            caller_name = caller_user.name
        return caller_name

    @api.constrains('voicetel_sip_enabled')
    def _voicetel_manage_sip_callflow(self):
        for rec in self:
            rec._voicetel_manage_channel_callflow('sip', rec.voicetel_sip_enabled)

    @api.constrains('voicemail_enabled')
    def _voicetel_manage_voicemail_enabled(self):
        for rec in self:
            rec._voicetel_manage_channel_callflow(
                'voicemail', rec.voicemail_enabled, prio=10)

    def _voicetel_manage_channel_callflow(self, channel, enable, prio=1):
        self.ensure_one()
        Callflow = self.env['connect.voicetel.user_callflow'].sudo()
        existing = Callflow.search([
            ('user', '=', self.id),
            ('callflow_type', '=', channel),
        ])
        if enable:
            if not existing:
                Callflow.create({
                    'user': self.id,
                    'callflow_type': channel,
                    'prio': prio,
                    'method': 'voicetel_render_{}'.format(channel),
                })
        else:
            existing.unlink()

    @api.onchange('voicetel_domain')
    def _restrict_voicetel_domain_change(self):
        if self.voicetel_sip_enabled and self.voicetel_sid:
            raise ValidationError(
                'You cannot change the SIP domain of an existing SIP account! '
                'Disable the SIP phone first!'
            )

    @api.model
    @api.private
    def voicetel_on_call_action(self, record_id, request):
        user = self.browse(record_id)
        user._voicetel_record_done_callflows(request)
        if user._voicetel_is_call_action_final(request):
            user._voicetel_clear_done_callflows(request)
            response = VoiceResponse()
            response.hangup()
            return response.to_xml()
        return user.voicetel_render(request)

    def _voicetel_clear_done_callflows(self, request):
        """Drop the walk bookkeeping once the call stops progressing."""
        self.ensure_one()
        channel = self.env['connect.channel'].sudo().search(
            [('sid', '=', request.get('CallSid'))], order='id desc'
        )
        call = channel.call
        if not call:
            return
        self.env['connect.voicetel.user_callflow_call'].sudo().search(
            [('call', '=', call.id)]
        ).unlink()

    def _voicetel_record_done_callflows(self, request):
        """Log the callflows the originate path already dialed.

        connect.settings.originate_call renders the dialplan before the
        channel exists, so voicetel_render() cannot log the callflows it used
        there. The action URL carries the ids instead; folding them into the
        ledger here keeps the stateful walk from ringing the same device
        twice.
        """
        self.ensure_one()
        callflow_ids = self._voicetel_parse_done_callflows(request)
        if not callflow_ids:
            return
        channel = self.env['connect.channel'].sudo().search(
            [('sid', '=', request.get('CallSid'))], order='id desc'
        )
        call = channel.call
        if not call:
            return
        done = self.env['connect.voicetel.user_callflow_call'].sudo()
        already = done.search([('call', '=', call.id)]).mapped('callflow').ids
        missing = self.env['connect.voicetel.user_callflow'].sudo().browse(
            [i for i in callflow_ids if i not in already]
        ).exists()
        if missing:
            done.create([
                {'call': call.id, 'callflow': flow.id} for flow in missing
            ])

    def _voicetel_is_call_action_final(self, request):
        """Whether the callflow walk must stop at this <Dial> action callback.

        The parent leg is reported in CallStatus -- still 'in-progress' while
        the caller is on the line -- and the outcome of the dialed leg in
        DialCallStatus. Only a leg that was never picked up may move on to
        the next device: one that was answered and then hung up has to end
        the call instead of ringing the rest of the callflow.
        """
        parent_status = request.get('CallStatus')
        if parent_status in ('completed', 'canceled', 'busy', 'failed',
                             'no-answer'):
            return True
        dial_status = request.get('DialCallStatus')
        if dial_status:
            return dial_status not in ('busy', 'no-answer', 'failed')
        return False
