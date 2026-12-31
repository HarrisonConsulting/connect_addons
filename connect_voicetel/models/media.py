# -*- coding: utf-8 -*-
"""Which media URLs the server may fetch, and with which credentials.

Recording, voicemail and MMS URLs arrive in webhook parameters, so they
are untrusted input. Core's media proxy only fetches a URL a provider
claims through _is_trusted_media_url, and _get_media_auth decides whether
the API key goes with it.

The same file holds where a voice agent meets VoiceTel. Nothing here
imports the voice agent: it finds connect.voicetel.media by name, and a
call reaches it only while its module is installed.
"""
import hashlib
import logging
import re
from datetime import timedelta
from urllib.parse import urlparse

from voiceml.models import CreateCallRequest

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from .voiceml_response import Connect, Dial, VoiceResponse

logger = logging.getLogger(__name__)

OUTBOUND_CONFIRMATION = 'connect.voicetel_outbound_pstn_confirmed'
ORIGINATE = 'connect.voicetel.originate'
CLAIM_LOCK = 16841
PENDING = 'pending'
PLACED = 'placed'
USER_CALLS_PER_HOUR = 60
COMPANY_CALLS_PER_DAY = 1000
OUTBOUND_OFF = ('Outbound calls to phone numbers are not confirmed on for this VoiceTel account, '
                'so no call was placed.')
NO_CALLER_ID = 'That caller ID is not one this VoiceTel account owns, so no call was placed.'
NO_TARGET = 'The media target is not one VoiceTel can carry, so no call was placed.'
NOT_A_NUMBER = 'The number to call is not in international form, so no call was placed.'
UNKNOWN_OUTCOME = ('A call was already requested under this key and its outcome is not known, '
                   'so no second call was placed.')
NOT_PLACED = 'VoiceTel did not place the call. It is not retried under this request key.'
NO_ACTOR = 'An authenticated Connect user is required to place a call.'
KEY_BOUND = 'This request key is bound to another number or caller ID, so no call was placed.'
EMERGENCY = 'Emergency and service numbers cannot be called by an agent.'
PREMIUM = 'Numbers that charge the caller, such as 900 and 976, cannot be called by an agent.'
HIGH_COST = 'Calls to that area code can cost far more than a normal call, so an agent cannot place them.'
OUTSIDE_SCOPE = 'An agent can call North America only, so no call was placed.'
USER_CAP = 'You have placed the most agent calls allowed in an hour. Try again later.'
COMPANY_CAP = 'This company has placed the most agent calls allowed in a day. Try again later.'
DECLINED = 'We cannot take your call right now. Goodbye!'
E164 = re.compile(r'\+[1-9][0-9]{7,14}')
SIP_URI = re.compile(r'sips?:[A-Za-z0-9._~+-]{1,128}@[A-Za-z0-9.-]{1,253}(?::[0-9]{1,5})?')
STREAM_URL_MAX = 2048
_NANP = re.compile(r'\+1([2-9]\d{2})([2-9]\d{2})\d{4}')
_PREMIUM_NPA = frozenset({'900', '976'})
_PREMIUM_EXCHANGE = frozenset({'976'})
# Dial plan members that are separate countries, billed as international by most carriers.
HIGH_COST_NPA = frozenset({
    '242', '246', '264', '268', '284', '345', '441', '473', '649', '658', '664',
    '721', '758', '767', '784', '809', '829', '849', '868', '869', '876'})


def refusal(to_e164):
    """The words that refuse this number to an agent, or None. Only North America passes."""
    found = _NANP.fullmatch(to_e164)
    if not found:
        return OUTSIDE_SCOPE
    area, exchange = found.groups()
    if re.fullmatch(r'[2-9]11', area) or re.fullmatch(r'[2-9]11', exchange):
        return EMERGENCY
    if area in _PREMIUM_NPA or exchange in _PREMIUM_EXCHANGE:
        return PREMIUM
    if area in HIGH_COST_NPA:
        return HIGH_COST
    return None


class VoiceTelMediaSettings(models.Model):
    _inherit = 'connect.settings'

    voicetel_media_hosts = fields.Char(
        string='VoiceTel Media Hosts',
        groups='base.group_system',
        help='Comma-separated extra hostnames the media proxy may fetch '
             'VoiceTel recordings from (e.g. a CDN). The VoiceTel API host '
             'is always trusted. The API key is only ever sent to the API '
             'host.')

    @api.model
    def _voicetel_media_host(self, media_url):
        """Hostname of media_url if it is https without userinfo, else None."""
        try:
            parsed = urlparse(media_url or '')
            if parsed.scheme != 'https' or parsed.username or parsed.password:
                return None
            return (parsed.hostname or '').lower() or None
        except ValueError:
            return None

    @api.model
    def _voicetel_media_host_set(self):
        hosts = {self._voicetel_api_host()}
        extra = self.sudo().get_param('voicetel_media_hosts') or ''
        hosts.update(h.strip().lower() for h in extra.split(',') if h.strip())
        hosts.discard('')
        return hosts

    @api.model
    def _is_trusted_media_url(self, media_url):
        host = self._voicetel_media_host(media_url)
        if host and host in self._voicetel_media_host_set():
            return True
        return super()._is_trusted_media_url(media_url)

    @api.model
    def _get_media_auth(self, media_url):
        """VoiceML API credentials, and only for the VoiceML API host.

        Recording media is served by the API with HTTP Basic auth. Once a
        tenant's own bucket took the recording the API redirects to a
        presigned S3 URL, and the key must not go there; nor over http,
        with userinfo, or to an extra media host.
        """
        host = self._voicetel_media_host(media_url)
        if host is None:
            return None
        if host != self._voicetel_api_host():
            return super()._get_media_auth(media_url)
        settings = self.sudo()
        account_sid = settings.get_param('voicetel_account_sid')
        api_key = settings.get_param('voicetel_api_key')
        if not (account_sid and api_key):
            return super()._get_media_auth(media_url)
        return (account_sid, api_key)


class VoiceTelMedia(models.AbstractModel):
    _name = 'connect.voicetel.media'
    _description = 'VoiceTel media targets and origination for a voice agent'

    # An agent call opens with the words in media['say'], such as the AI disclosure.
    _voice_says_first = True

    @api.model
    def _stream_url(self, url):
        """URL when a stream may open there, else None. The URL carries a token, so it is never logged."""
        if not isinstance(url, str) or len(url) > STREAM_URL_MAX or not url.isprintable():
            return None
        try:
            parsed = urlparse(url)
            ok = (parsed.scheme == 'wss' and parsed.hostname and not parsed.username
                  and not parsed.password and not parsed.fragment)
        except ValueError:
            return None
        return url if ok else None

    @api.model
    def _media_response(self, media):
        """The VoiceML that hands a call to MEDIA, or None when VoiceTel cannot carry it.

        A stream blocks until the socket closes, then the call ends. A SIP target is dialed
        once, for no longer than the company's call limit. Words in ``say`` come first.
        """
        if not isinstance(media, dict):
            return None
        response = VoiceResponse()
        if media.get('say'):
            response.say(media['say'])
        if media.get('kind') == 'stream' and self._stream_url(media.get('url')):
            response.append(Connect()).stream(media['url'])
        elif media.get('kind') == 'sip' and isinstance(media.get('uri'), str) and SIP_URI.fullmatch(media['uri']):
            limit = int(self.env['connect.settings'].sudo().get_param('call_duration_limit') or 0)
            dial = Dial(timeLimit=limit or None)
            dial.sip(media['uri'])
            response.append(dial)
        else:
            return None
        response.hangup()
        return response

    @api.model
    def _voice_inbound(self, number, request):
        """The VoiceML that answers a call to a number a voice agent answers.

        The agent side says whether it takes the call and where the media goes. A call with no
        sid cannot be admitted once, so it is not admitted.
        """
        request = request or {}
        call_ref = request.get('CallSid')
        caller = request.get('From') or request.get('Caller') or ''
        caller = caller if E164.fullmatch(caller) else ''
        media = call_ref and self.env['voice.conversation'].sudo()._admit_inbound(
            'voicetel', number.phone_number, caller, call_ref)
        company = self.env.company.sudo()
        if media and company.connect_ai_disclose_inbound:
            media = dict(media, say=company._connect_ai_disclosure())
        response = self._media_response(media)
        if response is None:
            response = VoiceResponse()
            response.say(DECLINED)
            response.hangup()
        return response.to_xml()

    @api.model
    def _outbound_confirmed(self):
        """Whether someone has confirmed that VoiceTel places calls to phone numbers on this account."""
        value = self.env['ir.config_parameter'].sudo().get_param(OUTBOUND_CONFIRMATION)
        return str(value).lower() in ('true', '1')

    @api.model
    def _transaction(self, operation):
        """Run OPERATION on its own committed cursor, so what it writes stands when the request rolls back.

        Tests replace only this boundary, to avoid real commits.
        """
        with self.env.registry.cursor() as cr:
            cr.execute('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')
            result = operation(api.Environment(cr, self.env.uid, {}))
            cr.commit()
            return result

    @api.model
    def _actor(self):
        user = self.env.user
        if not user.active or user._is_public() or user.share or not user.has_group('connect.group_user'):
            raise AccessError(NO_ACTOR)
        return user

    @api.model
    def _voice_originate(self, to_e164, from_e164, media, request_key):
        """Place the call that rings TO_E164 and hands the answered call to MEDIA. Returns the call sid.

        Refused, before anything is asked of VoiceTel, while outbound to phone numbers is not
        confirmed on, for a number the destination policy refuses, and past the actor's call caps.
        One request key places one call for one actor: a key whose outcome is unknown places none.
        """
        actor = self._actor()
        if not self._outbound_confirmed():
            raise UserError(OUTBOUND_OFF)
        if not isinstance(to_e164, str) or not E164.fullmatch(to_e164):
            raise UserError(NOT_A_NUMBER)
        words = refusal(to_e164)
        if words:
            raise UserError(words)
        if not isinstance(request_key, str) or not request_key:
            raise UserError('A request key is needed, so no call was placed.')
        caller = self.env['connect.user']._voicetel_owned_caller_id(from_e164)
        if not caller:
            raise UserError(NO_CALLER_ID)
        response = self._media_response(media)
        if response is None:
            raise UserError(NO_TARGET)
        digest = hashlib.sha256(request_key.encode()).hexdigest()
        company_id = self.env.company.id
        row_id, state, sid = self._transaction(
            lambda env: env[ORIGINATE]._claim(digest, actor.id, company_id, to_e164, caller))
        if state == PLACED:
            return sid
        if state == PENDING:
            raise UserError(UNKNOWN_OUTCOME)
        settings = self.env['connect.settings']
        status_url = settings.voicetel_webhook_url('voicetel/webhook/callstatus')
        try:
            channel = settings.get_voicetel_client().calls.create(CreateCallRequest(
                To=to_e164, From=caller, Twiml=response.to_xml(),
                StatusCallback=status_url, StatusCallbackMethod='POST',
                StatusCallbackEvent=['initiated', 'answered', 'completed']))
        except Exception as exc:
            # The request carried the stream address and its token, so nothing of it is logged.
            logger.warning('VoiceTel call request failed: %s', type(exc).__name__)
            raise UserError(NOT_PLACED) from None
        self._transaction(lambda env: env[ORIGINATE]._settle(row_id, channel.sid, actor.id, to_e164, caller))
        return channel.sid


class VoiceTelOriginate(models.Model):
    _name = ORIGINATE
    _description = 'A VoiceTel call an agent asked for, claimed before VoiceTel is asked'
    _order = 'id desc'

    key = fields.Char(
        required=True, readonly=True, index=True,
        help='The hash of the request key. The key itself is never kept.')
    company_id = fields.Many2one(
        'res.company', required=True, readonly=True, ondelete='restrict',
        help='The company the call was requested for.')
    user_id = fields.Many2one(
        'res.users', required=True, readonly=True, ondelete='restrict',
        help='The user the call was requested for. A key belongs to one user.')
    destination = fields.Char(required=True, readonly=True, help='The number the call rings.')
    caller = fields.Char(required=True, readonly=True, help='The caller ID the call is placed from.')
    state = fields.Selection(
        [(PENDING, 'Outcome unknown'), (PLACED, 'Placed')], required=True, readonly=True, default=PENDING,
        help='Whether VoiceTel answered the request. A call whose outcome is unknown is never retried.')
    sid = fields.Char(readonly=True, help="VoiceTel's name for the call, once VoiceTel answered.")

    _key_unique = models.Constraint(
        'UNIQUE(company_id, user_id, key)', 'This request key has already been used.')

    @api.model
    def _claim(self, key, user_id, company_id, destination, caller):
        """The row this request holds, as (id, state, sid). Call on the committed cursor.

        A key seen before returns its row, and only for the destination and caller it was
        claimed for. A new key is counted against the caps before it is claimed.
        """
        self.env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', [CLAIM_LOCK, user_id])
        rows = self.sudo()
        held = rows.search([('key', '=', key), ('user_id', '=', user_id), ('company_id', '=', company_id)], limit=1)
        if held:
            if (held.destination, held.caller) != (destination, caller):
                raise UserError(KEY_BOUND)
            return held.id, held.state, held.sid
        now = fields.Datetime.now()
        if rows.search_count([('user_id', '=', user_id), ('create_date', '>=', now - timedelta(hours=1))]) >= USER_CALLS_PER_HOUR:
            raise UserError(USER_CAP)
        if rows.search_count([('company_id', '=', company_id), ('create_date', '>=', now - timedelta(days=1))]) >= COMPANY_CALLS_PER_DAY:
            raise UserError(COMPANY_CAP)
        row = rows.create({'key': key, 'user_id': user_id, 'company_id': company_id,
                           'destination': destination, 'caller': caller})
        return row.id, None, None

    @api.model
    def _settle(self, row_id, sid, user_id, destination, caller):
        """Record the call VoiceTel placed, and open its row in the call ledger. Call on the committed cursor."""
        self.sudo().browse(row_id).write({'sid': sid, 'state': PLACED})
        self.env['connect.channel'].sudo().create({
            'sid': sid, 'technical_direction': 'outbound-api', 'call_type': 'phone',
            'caller_user': user_id, 'called': destination, 'caller': caller})
