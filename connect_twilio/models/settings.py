# -*- coding: utf-8 -*-
import logging
import re
from urllib.parse import quote, urljoin, urlparse

from odoo import _, fields, models, api
from odoo.exceptions import ValidationError
from twilio.request_validator import RequestValidator
from twilio.rest import Client

from odoo.addons.connect.models.media_fetch import has_dot_segment, path_is_under
from odoo.addons.connect.models.settings import debug
from odoo.addons.connect.models.shared_defaults import install_column_defaults

from . import s3_utils
from ..tools.contact_http_client import ContactHttpClient


logger = logging.getLogger(__name__)

# Where Twilio's unsecured media redirect lands: path-style S3 in its own bucket.
TWILIO_MEDIA_S3_HOST = 's3-external-1.amazonaws.com'
TWILIO_MEDIA_S3_PATH = '/media.twiliocdn.com/'

TWILIO_LOG_LEVEL = logging.WARNING

MAX_EXTEN_LEN = 4

TWILIO_PROTECTED_FIELDS = [
    "display_auth_token",
    "display_twilio_api_secret",
]

TWILIO_EDGES = [
    ('ashburn', 'US East Coast (Virginia)'),
    ('umatilla', 'US West Coast (Oregon)'),
    ('dublin', 'Ireland'),
    ('frankfurt', 'Frankfurt'),
    ('sydney', 'Australia'),
    ('sao-paulo', 'Brazil'),
    ('tokyo', 'Japan'),
    ('singapore', 'Singapore'),
]


def format_connect_response(text):
    if not isinstance(text, str):
        text = str(text)
    symbol_pattern = re.compile(r"(\x08.)|\x08")
    text = symbol_pattern.sub("", text)
    color_pattern = re.compile(r"\x1b\[[\d;]+m")
    text = color_pattern.sub("", text)
    return text


def strip_number(number):
    """Strip number formatting"""
    if not isinstance(number, str):
        return number
    pattern = r"[\s\(\)\-\+]"
    return re.sub(pattern, "", number).lstrip("0")


class Settings(models.Model):
    _inherit = "connect.settings"

    def init(self):
        super().init()
        install_column_defaults(self, ('twilio_region', 'twilio_edge', 'aws_region'))

    account_sid = fields.Char(string="Account SID", help='Twilio account Connect works in.')
    # Never grant this to connect.group_webhook: the webhook user is the
    # identity of all public webhook controllers, and get_param() returns
    # groups-restricted fields to group members. Signature validation in
    # the controllers reads the token via sudo() and is not affected.
    auth_token = fields.Char(groups="base.group_erp_manager", help='Auth token of the Twilio account.')
    display_auth_token = fields.Char(help='Masked auth token shown in settings.')
    twilio_api_key = fields.Char(help='API key Connect signs Twilio requests with.')
    twilio_api_secret = fields.Char(groups="base.group_erp_manager", help='Secret of the API key.')
    display_twilio_api_secret = fields.Char(help='Masked API secret shown in settings.')
    twilio_balance = fields.Char(readonly=True, help='Account balance Twilio last reported.')
    twilio_region = fields.Selection([
        ('us1', 'US East (Virginia)'),
        ('ie1', 'Ireland (Dublin)'),
        ('au1', 'Australia (Sydney)'),
    ], default='us1', required=True, help="Twilio region the account's data lives in.")
    twilio_edge = fields.Selection(
        selection=TWILIO_EDGES, required=True, default='ashburn',
        help='Twilio edge location calls connect through.',
    )
    twilio_auto_sync = fields.Boolean(default=True,
        help='Keep numbers, applications and domains in step with Twilio by themselves.')
    twilio_verify_requests = fields.Boolean(
        default=True, string="Verify Twilio Requests",
        help='Check that every webhook request really comes from Twilio.',
    )
    fetch_call_prices = fields.Boolean(
        default=False,
        string="Fetch Call Prices",
        help="Enable fetching call prices from Twilio API after call completion."
    )
    rest_provider = fields.Selection(
        selection_add=[('twilio', 'Twilio')],
        ondelete={'twilio': 'set null'},
    )
    webrtc_provider = fields.Selection(
        selection_add=[('twilio', 'Twilio WebRTC (browser phone)')],
        ondelete={'twilio': 'set default'},
    )
    recording_storage = fields.Selection(
        selection_add=[('twilio', 'Twilio')],
        ondelete={'twilio': 'set default'},
    )
    region_auth_token = fields.Char(
        groups='base.group_erp_manager,connect.group_webhook',
        help='Regional Twilio auth token when not using us1.',
    )
    display_region_auth_token = fields.Char(
        help='Masked regional auth token shown in the form.',
    )

    @api.model
    def _twilio_param(self, key, legacy):
        """ir.config_parameter key, else the connect.settings column.

        Boolean parameters are the strings 'True' and 'False'. 'True' and
        '1' are True. A missing row falls back; a stored 'False' does not.
        """
        value = self.env['ir.config_parameter'].sudo().get_param(key)
        if value not in (False, None, ''):
            field = self._fields.get(legacy)
            if field is not None and field.type == 'boolean':
                return value in ('True', '1')
            return value
        return self.sudo().get_param(legacy)

    @api.model
    def _get_media_auth(self, media_url):
        """Twilio API credentials, and only for Twilio's own hosts.

        Recording media needs HTTP Basic auth whenever the account requires
        it. The host check is not cosmetic: an account with External Storage
        hands out a bucket URL of its own, and the Twilio auth token must not
        be sent there (that media needs the bucket's credentials, which
        Connect does not hold -- the player will report a 0-second recording
        and the proxy logs the upstream status).
        """
        if not self.env.su:
            return None
        parsed = urlparse(media_url or '')
        if parsed.scheme != 'https':
            return None
        host = (parsed.hostname or '').lower()
        if host != 'twilio.com' and not host.endswith('.twilio.com'):
            return super()._get_media_auth(media_url)
        account_sid = self._twilio_param(
            'connect_twilio.account_sid', 'account_sid')
        auth_token = self._twilio_param(
            'connect_twilio.auth_token', 'auth_token')
        if not (account_sid and auth_token):
            return super()._get_media_auth(media_url)
        return (account_sid, auth_token)

    @api.model
    def _provider_can_delete_media(self):
        return True

    @api.model
    def _is_trusted_media_url(self, media_url):
        """Admit Twilio's media hosts, and the account's own S3 bucket.

        Twilio hosts are twilio.com and its subdomains, plus the places its
        media redirect lands: the twiliocdn.com subdomains (mms.twiliocdn.com
        for secured media) and Twilio's media bucket on S3. All over HTTPS
        with no userinfo. Credentials still go only to twilio.com hosts.
        External Storage media is admitted only when S3 recordings are enabled
        and the URL is in the configured bucket.
        """
        parsed = urlparse(media_url or '')
        host = (parsed.hostname or '').lower()
        if parsed.scheme != 'https' or parsed.username or parsed.password:
            return super()._is_trusted_media_url(media_url)
        if has_dot_segment(parsed.path):
            return False
        if host == 'twilio.com' or host.endswith('.twilio.com'):
            return True
        if host.endswith('.twiliocdn.com'):
            return True
        if host == TWILIO_MEDIA_S3_HOST and path_is_under(parsed.path, TWILIO_MEDIA_S3_PATH):
            return True
        if self.get_param('s3_recordings_enabled') and s3_utils.is_s3_media_url(
                media_url, self.get_param('aws_s3_bucket_name')):
            return True
        return super()._is_trusted_media_url(media_url)

    @api.model
    def _validate_twilio_request(self, httprequest, data):
        """Validate a Twilio request and fail closed on every missing precondition.

        Every public Twilio webhook controller in the estate shares this
        policy, so a newly added integration cannot interpret a disabled
        setting or a missing credential as permission to accept an unsigned
        request. Callers must pass form-body parameters only, never the
        merged route kwargs: Twilio signs the full request URL -- query
        string included -- plus the POST body, so folding the query string
        into the params a second time makes every URL that carries one fail
        validation.
        """
        settings = self.sudo()
        if not settings.get_param('twilio_verify_requests'):
            logger.critical(
                'SECURITY: Twilio webhook signature verification is '
                'disabled; rejecting the request.'
            )
            return False
        auth_token = settings._twilio_param(
            'connect_twilio.auth_token', 'auth_token')
        if not auth_token:
            logger.critical(
                'SECURITY: Twilio webhook signature verification has no '
                'auth token; rejecting the request.'
            )
            return False
        url = httprequest.url.replace('http:', 'https:', 1)
        signature = httprequest.headers.get('X-Twilio-Signature', '')
        try:
            request_valid = RequestValidator(auth_token).validate(
                url, data, signature)
        except Exception:  # malformed input and validator errors fail closed
            logger.exception(
                'Twilio signature validation failed unexpectedly for %s',
                httprequest.path,
            )
            return False
        if not request_valid:
            if httprequest.url.startswith('http:'):
                logger.error('Twilio requires HTTPS to be configured.')
            else:
                account_sid = settings._twilio_param(
                    'connect_twilio.account_sid', 'account_sid') or ''
                logger.error(
                    'Twilio request signature is invalid for %s; '
                    'signature_header_present=%s signature_len=%s '
                    'account=%s…',
                    httprequest.path,
                    bool(signature),
                    len(signature),
                    account_sid[:8],
                )
        return request_valid

    @api.model
    def get_client(self):
        try:
            # connect.settings is admin-only. _twilio_param reads with sudo,
            # so no caller-level model access check is needed here.
            account_sid = self._twilio_param(
                "connect_twilio.account_sid", "account_sid")
            auth_token = self._twilio_param(
                "connect_twilio.auth_token", "auth_token")
            client = Client(account_sid, auth_token)
            twilio_region = self._twilio_param(
                "connect_twilio.region", "twilio_region")
            if twilio_region:
                client.region = twilio_region
            twilio_edge = self._twilio_param(
                "connect_twilio.edge", "twilio_edge")
            if twilio_edge:
                client.edge = twilio_edge
            client.http_client = ContactHttpClient(self.env, client.http_client)
            client.http_client.logger.setLevel(TWILIO_LOG_LEVEL)
            return client
        except Exception as e:
            if "Credentials are required" in str(e):
                raise ValidationError(_("Set Twilio API keys first!"))
            else:
                raise

    def sync(self):
        if not (
            self._twilio_param("connect_twilio.account_sid", "account_sid")
            and self._twilio_param("connect_twilio.auth_token", "auth_token")
        ):
            raise ValidationError(_("You must set account SID and Auth token!"))
        api_url_check = self.check_api_url()
        if api_url_check:
            raise ValidationError(api_url_check)
        try:
            self.env["connect.twilio.twiml"].sync()
            self.env["connect.twilio.domain"].sync()
            self.env["connect.twilio.number"].sync()
            self.env["connect.twilio.outgoing_callerid"].sync()
            self.env["connect.whatsapp_sender"].sync()
            self.env["connect.message_content_template"].sync()
            self.connect_notify("Twilio account synced successfully", title="Sync Complete")
        except Exception as e:
            if 'errors/20003' in str(e):
                raise ValidationError(
                    _('Error authenticating requests to the Twilio API! Check your Auth Key!')
                )
            else:
                raise

    def compute_sip_uri(self, user):
        return "sip:{}".format(self.env.user.connect_user.uri)

    def get_external_call_route(self, number, callerId, status_url):
        call_duration_limit = int(self.sudo().get_param('call_duration_limit'))
        twiml = """
        <Response>
            <Dial callerId="{}" timeLimit="{}"><Number statusCallback='{}' statusCallbackEvent='initiated answered completed'>{}</Number></Dial>
        </Response>
        """.format(
            callerId, call_duration_limit, status_url, number
        )
        return twiml

    @api.model
    def originate_call(self, number, res_model=None, res_id=None, user=None, whatsapp_call=False, origin_nonce=None, **kwargs):
        whatsapp_sender = False
        if whatsapp_call:
            # Revalidate before licensing, credentials, routing or call history.
            actor = user or self.env.user
            whatsapp_sender = self.env['connect.user'].with_user(actor)._get_usable_whatsapp_sender('call')
        # Dispatch by the user's click-to-call provider; fall through to
        # other installed telephony modules when it is not Twilio.
        if self._get_originate_provider(user) != 'twilio':
            return super().originate_call(
                number, res_model=res_model, res_id=res_id, user=user,
                whatsapp_call=whatsapp_call, origin_nonce=origin_nonce, **kwargs)
        number = self.env['connect.user'].validate_dial_number(
            number, res_id if res_model == 'res.partner' else False)
        number = strip_number(number)
        if len(number) > MAX_EXTEN_LEN:
            number = "+{}".format(number)
        client = self.get_client()
        partner_id = False
        obj = self.env[res_model].browse(res_id) if res_model and res_id else False
        caller_name = ""
        if res_model == "res.partner" and obj:
            partner_id = res_id
            caller_name = obj.display_name
        elif obj and hasattr(obj, "partner_id") and obj.partner_id:
            partner_id = obj.partner_id.id
            caller_name = obj.partner_id.display_name
        elif obj and hasattr(obj, "partner") and obj.partner:
            partner_id = obj.partner.id
            caller_name = obj.partner.display_name
        if not user:
            user = self.env.user
        if not user.connect_user:
            raise ValidationError(_("User does not have a SIP username defined!"))
        requested_caller = kwargs.get('caller_id') or kwargs.get('CallerId')
        if requested_caller:
            user.connect_user._twilio_external_caller_id(requested_caller)
        first_flow = self.env['connect.twilio.user_callflow'].search([
            ('user', '=', user.connect_user.id),
            ('callflow_type', 'in', ['client', 'sip'])
        ], order='prio', limit=1)
        if first_flow.callflow_type == 'sip':
            to = self.compute_sip_uri(user)
        else:
            to = (
                "client:{}?autoAnswer=yes&Partner={}&CallerName={}".format(
                    user.connect_user.uri,
                    partner_id or '',
                    caller_name or ''
                )
            )
            if origin_nonce:
                # Only the tab that placed the call auto-answers it; every
                # other device signed in as this user ignores the ring.
                to += "&Origin={}".format(quote(str(origin_nonce)))
        if "client:" in to:
            # The widget labels the call from this parameter -- and reads the
            # whatsapp: prefix as "show the WhatsApp badge". The plus is
            # dropped because it decodes as a space in a query string.
            display_number = (number or '').replace("+", "")
            if whatsapp_call:
                display_number = "whatsapp:{}".format(display_number)
            to += "&From={}".format(display_number)
        exten = self.env["connect.twilio.exten"].search(
            [("number", "=", number)], limit=1
        )
        api_url = self.sudo().get_param("api_url")
        edge = (
            self.twilio_edge
            or self._twilio_param('connect_twilio.edge', 'twilio_edge')
        )
        status_url = urljoin(
            api_url, "twilio/webhook/callstatus#e={}".format(edge)
        )
        if exten:
            # An extension-less caller must still present an identity: an
            # empty caller ID makes Twilio substitute an arbitrary number.
            callerId = user.connect_user.twilio_caller_id()
            # Rendering the destination dialplan is system work: it reads the
            # callee's connect.user, which the record rules keep private to
            # its owner. Without sudo, calling a colleague's extension fails
            # with an AccessError on connect.user.
            twiml = exten.sudo().render(request={'Caller': callerId, 'Called': number})
        else:
            if whatsapp_call:
                pbx_user = user.connect_user
                sender = whatsapp_sender
                caller_number = sender.number if sender else False
                if not caller_number:
                    raise ValidationError(
                        _("You must configure a WhatsApp sender!")
                    )
                callerId = "whatsapp:{}".format(caller_number)
                twiml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Dial callerId="{}">
        <WhatsApp statusCallback="{}" statusCallbackEvent="ringing answered completed">{}</WhatsApp>
    </Dial>
</Response>""".format(callerId, status_url, number)
            else:
                callerId = user.connect_user._twilio_external_caller_id(
                    kwargs.get('caller_id') or kwargs.get('CallerId'))
                twiml = self.get_external_call_route(
                    number, callerId, status_url
                )
        record = self.env['connect.settings'].sudo().calls_are_recorded(
            user=self.env.user.connect_user)
        record_status_url = urljoin(
            api_url, "twilio/webhook/recordingstatus#e={}".format(edge)
        )
        # The leg created here is an ordinary voice call to the agent's
        # browser client; only the TwiML it executes talks WhatsApp. A
        # "whatsapp:" caller ID is meaningless as the From of that voice leg
        # -- Twilio accepted the create but reported From=None and killed the
        # call as busy in the same second, so the <WhatsApp> verb never ran
        # and a WhatsApp click-to-call silently did nothing. Keep the
        # whatsapp: identity inside <Dial callerId="...">, and present a real
        # voice caller ID on the outer leg.
        client_leg_caller_id = callerId
        if whatsapp_call and str(callerId or '').startswith('whatsapp:'):
            client_leg_caller_id = (
                user.connect_user.twilio_outgoing_callerid.number
                or self.env['connect.twilio.outgoing_callerid'].search(
                    [('is_default', '=', True)], limit=1).number
                or user.connect_user.twilio_caller_id()
            )
        debug(self, 'Originate destination TwiML: {}'.format(twiml))
        channel = client.calls.create(
            twiml=twiml,
            to=to,
            from_=client_leg_caller_id,
            status_callback=status_url,
            record=record,
            recording_channels="dual",
            recording_status_callback=record_status_url,
            recording_status_callback_event=["completed"],
            status_callback_event=["initiated", "answered", "completed"],
        )
        self.env["connect.channel"].sudo().create(
            {
                "sid": channel.sid,
                "technical_direction": "outbound-api",
                # Only this leg knows the call is WhatsApp: its From is a
                # plain voice caller ID and its To is the agent's client:
                # URI, so the status webhook can only report a phone leg.
                # The ledger takes the call's type from here.
                "call_type": 'whatsapp' if whatsapp_call else 'phone',
                "caller_user": user.id,
                "caller_pbx_user": user.connect_user.id,
                "partner": partner_id,
                "called": number,
                "caller": callerId,
            }
        )

    @api.onchange('twilio_region')
    def _reset_twilio_edge(self):
        if self.twilio_region == 'us1':
            self.twilio_edge = 'ashburn'
        elif self.twilio_region == 'ie1':
            self.twilio_edge = 'dublin'
        elif self.twilio_region == 'au1':
            self.twilio_edge = 'sydney'

    def get_twilio_balance(self):
        """Fetch current Twilio account balance"""
        try:
            client = self.get_client()
            try:
                balance_item = client.api.v2010.account.balance.fetch()
                currency = getattr(balance_item, 'currency', 'USD')
                balance_value = getattr(balance_item, 'balance', '0.00')
                balance = "${} {}".format(balance_value, currency)
            except Exception as balance_error:
                if (
                    '20404' in str(balance_error)
                    or 'not found' in str(balance_error).lower()
                ):
                    balance = "Balance API not available for this account"
                    self.set_param('twilio_balance', balance)
                    self.connect_notify(
                        "Twilio Balance: {}. The balance endpoint may not be "
                        "available for your account type or region.".format(
                            balance
                        ),
                        title="Balance Info",
                    )
                    return balance
                else:
                    raise balance_error
            self.set_param('twilio_balance', balance)
            self.connect_notify(
                "Twilio Balance: {}".format(balance), title="Balance Update"
            )
            return balance
        except Exception as e:
            error_msg = "Failed to fetch Twilio balance: {}".format(str(e))
            self.connect_notify(error_msg, title="Balance Error", warning=True)
            raise ValidationError(error_msg)

    def write(self, vals):
        if self.env.context.get("skip_protected_fields"):
            return super(Settings, self).write(vals)
        res = super(Settings, self).write(vals)
        changed_fields = {}
        for field_name in TWILIO_PROTECTED_FIELDS:
            if vals.get(field_name):
                changed_fields.update(
                    {
                        field_name.replace("display_", ""): vals.get(
                            field_name
                        ),
                        field_name: "*" * len(vals.get(field_name)),
                    }
                )
        if changed_fields:
            self.with_context(
                skip_protected_fields=True
            ).sudo().write(changed_fields)
        self.env.registry.clear_cache()
