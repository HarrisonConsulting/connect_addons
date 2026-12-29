import functools
import inspect
import json
import logging
import os
import re
import string
import random

import httpx
import openai
from odoo import fields, models, api, release
from odoo.exceptions import AccessError, ValidationError, UserError
from ..tools.callback_url import CALLBACK_URL, callback_origin


logger = logging.getLogger(__name__)

# What a call on the person's own phone can be doing, as the panel understands it.
CALL_STATES = frozenset((
    'calling', 'first_leg_answered', 'connecting', 'in_call', 'ended', 'failed', 'unknown',
))

MAX_EXTEN_LEN = 4
PROTECTED_FIELDS = [
    "display_openai_api_key",
]

# HTTP request timeouts: (connect_timeout_secs, read_timeout_secs)
HTTP_DOWNLOAD_TIMEOUT = (10, 60)
HTTP_API_TIMEOUT = (10, 30)


def debug(rec, message, level="info"):
    caller_module = inspect.stack()[1][3]
    if level == "info":
        fun = logger.info
    elif level == "warning":
        fun = logger.warning
        fun("++++++ {}: {}".format(caller_module, message))
    elif level == "error":
        fun = logger.error
        fun("++++++ {}: {}".format(caller_module, message))
    if rec.env["connect.settings"].sudo().get_param("debug_mode"):
        rec.env["connect.debug"].sudo().create(
            {
                "model": str(rec),
                "message": caller_module + ": " + message,
            }
        )
        if level == "info":
            fun("++++++ {}: {}".format(caller_module, message))


def format_connect_response(text):
    if not isinstance(text, str):
        text = str(text)
    symbol_pattern = re.compile(r"(\x08.)|\x08")
    text = symbol_pattern.sub("", text)
    color_pattern = re.compile(r"\x1b\[[\d;]+m")
    text = color_pattern.sub("", text)
    return text


def generate_password():
    characters = [
        random.choice(string.ascii_lowercase),
        random.choice(string.ascii_uppercase),
        random.choice(string.digits),
    ]
    characters += random.choices(string.ascii_letters + string.digits, k=20)
    random.shuffle(characters)
    return "".join(characters)


def strip_number(number):
    if not isinstance(number, str):
        return number
    pattern = r"[\s\(\)\-\+]"
    return re.sub(pattern, "", number).lstrip("0")


class Settings(models.Model):
    _name = "connect.settings"
    _description = "Settings"

    name = fields.Char(compute="_get_name")
    debug_mode = fields.Boolean()
    openai_api_key = fields.Char(groups="base.group_erp_manager")
    display_openai_api_key = fields.Char()
    number_search_operation = fields.Selection(
        [("=", "Equal"), ("like", "Like")], default="=", required=True
    )
    proxy_recordings = fields.Boolean(
        help="Re-stream recordings using Odoo user auth.", default=True
    )
    transcript_calls = fields.Boolean()
    delete_recording_after_transcription = fields.Boolean(
        string='Delete the recording after transcription',
        help=(
            "Once a recording is transcribed and summarised, delete our copy "
            "and its attachment. The transcript and summary remain on the "
            "linked call."
        ),
    )
    transcript_provider = fields.Selection(
        selection=[('openai', 'Open AI')], default='openai', required=True
    )
    openai_summary_model = fields.Selection(
        selection=[
            ('gpt-5.4-mini', 'GPT-5.4 mini'),
            ('gpt-4o', 'GPT-4o'),
        ],
        default='gpt-5.4-mini',
        required=True,
    )
    summary_prompt = fields.Text(
        required=True, default="Summarise this phone call"
    )
    register_summary = fields.Boolean(
        default=True, help="Register summary at partner of reference chat."
    )
    instance_uid = fields.Char("Instance UID", compute="_get_instance_data")
    api_url = fields.Char("API URL", compute="_get_instance_data")
    api_fallback_url = fields.Char("API Fallback URL")
    web_base_url = fields.Char(compute="_get_instance_data", string="Odoo URL")
    call_duration_limit = fields.Integer(compute="_get_instance_data", string="Call Duration Limit (seconds)")

    def _get_instance_data(self):
        for rec in self:
            rec.instance_uid = (
                self.env["ir.config_parameter"].sudo().get_param("connect.instance_uid")
            )
            rec.api_url = (
                self.env["ir.config_parameter"].sudo().get_param("connect.api_url")
            )
            rec.web_base_url = (
                self.env["ir.config_parameter"].sudo().get_param("web.base.url")
            )
            rec.call_duration_limit = int(
                self.env["ir.config_parameter"]
                .sudo()
                .get_param("connect.call_duration_limit", "7200")
            )

    @api.model
    def connect_notify(
        self, message, title="Connect", notify_uid=None, sticky=False, warning=False
    ):
        if not notify_uid:
            notify_uid = self.env.uid

        if release.version_info[0] < 15:
            self.env["bus.bus"].sendone(
                "connect_actions_{}".format(notify_uid),
                {
                    "action": "notify",
                    "message": message,
                    "title": title,
                    "sticky": sticky,
                    "warning": warning,
                },
            )
        else:
            self.env["bus.bus"]._sendone(
                "connect_actions_{}".format(notify_uid),
                "connect_notify",
                {
                    "message": message,
                    "title": title,
                    "sticky": sticky,
                    "warning": warning,
                },
            )

        return True

    @api.model
    def _notify_call_state(self, uid, payload):
        """Tell one user's browsers how a server-originated call is going.

        `call_ref` is the idempotency_key the press sent to originate_call, so a
        browser that never got the answer to that request still finds its call.
        `reason_code` is neutral, never a carrier's word, and the panel turns it
        into wording. `since` is when this state began and defaults to now.

        Anyone signed in could listen on this channel, so nothing else goes in the
        message: no number, and call_ref is no authority. A provider's
        _softphone_hangup method checks whose call it is.
        """
        state = payload.get('state')
        if state not in CALL_STATES:
            raise ValueError('Unknown call state: %s' % state)
        since = payload.get('since') or fields.Datetime.now()
        self.env['bus.bus']._sendone(
            'connect_actions_{}'.format(uid),
            'connect_call_state',
            {
                'call_ref': payload['call_ref'],
                'line_key': payload.get('line_key') or '',
                'state': state,
                'reason_code': payload.get('reason_code') or '',
                'since': fields.Datetime.to_string(fields.Datetime.to_datetime(since)),
            },
        )

    @api.model
    def connect_reload_view(self, model):
        if release.version_info[0] < 15:
            msg = {
                "action": "reload_view",
                "model": model,
            }
            self.env["bus.bus"].sendone("connect_actions", json.dumps(msg))
        else:
            msg = {"model": model}
            self.env["bus.bus"]._sendone("connect_actions", "reload_view", msg)

    @api.model
    def set_defaults(self):
        api_url = self.get_param("api_url")
        if not api_url:
            web_base_url = (
                self.env["ir.config_parameter"].sudo().get_param("web.base.url")
            )
            self.env["ir.config_parameter"].set_param("connect.api_url", web_base_url)

    @api.model
    def _callback_url(self, provider):
        """The public https address PROVIDER's callbacks are built on, without a closing slash, or ''.

        PROVIDER is its `connect.tool` adapter key. One provider may have an address of its own; without one it
        uses `connect.api_url`, then `web.base.url`, like every other. An address of its own that is not a plain
        https address answers '' and never the shared one, so a mistake does not move calls somewhere else.
        """
        parameters = self.env['ir.config_parameter'].sudo()
        own = parameters.get_param(CALLBACK_URL % provider)
        if own:
            return callback_origin(own)
        shared = (parameters.get_param('connect.api_url') or parameters.get_param('web.base.url') or '').rstrip('/')
        return shared if shared.startswith('https://') else ''

    @api.model
    def _get_name(self):
        for rec in self:
            rec.name = "General Settings"

    def open_settings_form(self, view_xmlid="connect.connect_settings_form", name="General Settings"):
        rec = self.search([])
        if not rec:
            rec = self.sudo().with_context(no_constrains=True).create({})
        else:
            rec = rec[0]
        return {
            "type": "ir.actions.act_window",
            "res_model": "connect.settings",
            "res_id": rec.id,
            "name": name,
            "view_mode": "form",
            "view_id": self.env.ref(view_xmlid).id,
            "target": "current",
        }

    def _register_hook(self):
        """Wrap the final originate_call() so every provider records where
        the click-to-call came from, and the contact gate admits it.

        Provider modules override originate_call() and the one that handles
        the call never reaches this base class, so the origin cannot be
        captured in the method body. The fully composed class is patched
        once per registry instead (the same technique base_automation uses);
        functools.wraps keeps the method's api decorations for call_kw.
        """
        res = super()._register_hook()
        cls = type(self)
        original = cls.originate_call
        if getattr(original, '_connect_remembers_origin', False):
            return res

        @functools.wraps(original)
        def originate_call(self, number=None, res_model=None, res_id=None,
                           *args, **kwargs):
            user = kwargs.get('user') or (args[0] if args else None)
            self._check_originate_line(user)
            try:
                provider = self._get_originate_provider(user)
            except UserError:
                provider = ''
            gate = self.env['connect.contact.gate']
            with gate._wrapper_admission(provider, 'call', number, res_model, res_id):
                caller_id = kwargs.pop('caller_id', None)
                if caller_id:
                    self = self.with_context(connect_caller_id=caller_id)
                self._remember_originate_origin(number, res_model, res_id, user)
                return original(self, number, res_model, res_id, *args, **kwargs)

        originate_call._connect_remembers_origin = True
        cls.originate_call = originate_call
        return res

    @api.model
    def _remember_originate_origin(self, number, res_model, res_id, user=None):
        """Remember the record a click-to-call was started from, so the
        outgoing call can post its log and summary to that record's chatter
        (connect.call._assign_originate_origin)."""
        try:
            if not (number and res_model and res_id) or res_model not in self.env:
                return
            record = self.env[res_model].browse(int(res_id)).exists()
            if not record or not hasattr(record, 'message_post') or not record.has_access('read'):
                return
            if isinstance(user, int):
                user = self.env['res.users'].browse(user)
            connect_user = (user or self.env.user).sudo().connect_user[:1]
            if not connect_user:
                return
            connect_user._set_originate_origin({
                'model': res_model,
                'res_id': record.id,
                'number': connect_user._originate_digits(number),
                'at': fields.Datetime.to_string(fields.Datetime.now()),
            })
        except Exception:
            logger.exception('Cannot remember the click-to-call origin')

    @api.model
    def originate_call(self, number, res_model=None, res_id=None, user=None, **kwargs):
        """Dispatch click-to-call to the telephony provider chosen on the
        connect.user (originate_provider). With a single provider module
        installed the choice is implicit. Provider modules override this
        method: handle the call when _get_originate_provider(user) returns
        their key, otherwise fall through to super().
        """
        raise UserError(
            'No telephony module can handle this call. Install a telephony '
            'module (Twilio, FreeSWITCH, Asterisk) and select a click-to-call '
            'provider on the Connect user.')

    def _context_tool(self, selection_values):
        """Tool from context when its adapter is one of selection_values.

        connect_tool_id wins. connect_campaign_id is used only when that
        model is loaded and its tool points at a voice system. Anything
        else, including sip, falls through to an empty recordset.
        """
        tool_id = self.env.context.get('connect_tool_id')
        if tool_id:
            tool = self.env['connect.tool'].sudo().browse(tool_id).exists()
            if tool.adapter in selection_values:
                return tool
        campaign_id = self.env.context.get('connect_campaign_id')
        if campaign_id and 'connect.campaign' in self.env:
            campaign_model = self.env['connect.campaign'].sudo()
            tool_field = campaign_model._fields.get('tool_id')
            if (tool_field and tool_field.type == 'many2one'
                    and tool_field.comodel_name == 'connect.tool'):
                tool = campaign_model.browse(campaign_id).exists().tool_id
                if tool.adapter in selection_values:
                    return tool
        return self.env['connect.tool']

    def _context_provider_key(self, selection_values):
        """Adapter of the context tool, or False. See _context_tool."""
        return self._context_tool(selection_values).adapter

    @api.model
    def _check_originate_line(self, user=None):
        """Refuse a caller naming a tool or campaign that is not their own line.

        Rows are self-grantable by RPC, so this is one part of a line's authority,
        not all of it. A caller who names a tool or campaign must hold that tool
        as a line and can only call as themselves. A call with no such context
        resolves the caller's own provider and is not this fence's business, and
        code running as superuser brings its own authority.
        """
        context = self.env.context
        if self.env.su or not (context.get('connect_tool_id') or context.get('connect_campaign_id')):
            return
        user_id = user.id if isinstance(user, models.BaseModel) else user
        if user_id and user_id != self.env.user.id:
            raise AccessError('You can only place a call on a line as yourself.')
        options = self.env['connect.user']._fields['originate_provider'].get_values(self.env)
        tool = self._context_tool(options)
        if not tool:
            return
        connect_user = self.env['connect.user'].sudo().search(
            [('user', '=', self.env.user.id)], limit=1)
        if not connect_user or tool not in connect_user._phone_line_tools():
            raise AccessError('This line is not assigned to you.')

    @api.model
    def _get_originate_provider(self, user=None):
        """Resolve the provider key used to originate calls for the user."""
        options = self.env['connect.user']._fields['originate_provider'].get_values(self.env)
        context_key = self._context_provider_key(options)
        if context_key:
            return context_key
        odoo_user = user or self.env.user
        connect_user = self.env['connect.user'].sudo().search(
            [('user', '=', odoo_user.id)], limit=1)
        if connect_user:
            adapter = connect_user.first_tool('voice').adapter
            if adapter in options:
                return adapter
        provider = connect_user.originate_provider
        if provider:
            return provider
        if len(options) == 1:
            return options[0]
        if not options:
            raise UserError('No telephony module is installed.')
        raise UserError(
            'Several telephony modules are installed. Select a click-to-call '
            'provider on the Connect user (Connect > Users).')

    @api.model
    def calls_are_recorded(self, user=None, callflow=None, channel=None):
        """Whether this call should be recorded from the start.

        A stop during the call wins over every default. Otherwise the
        account-wide switch records the call, and a user or callflow flag
        records it when that switch is off.
        """
        if channel is not None and channel._recording_was_stopped():
            return False
        if self.sudo().get_param('record_all_calls'):
            return True
        if user is not None and user.record_calls:
            return True
        if callflow is not None and callflow.record_calls:
            return True
        return False

    @api.model
    def _get_message_provider(self, user=None):
        """Resolve the provider key used to send messages for the user."""
        options = self.env['connect.user']._fields['message_provider'].get_values(self.env)
        context_key = self._context_provider_key(options)
        if context_key:
            return context_key
        odoo_user = user or self.env.user
        connect_user = self.env['connect.user'].sudo().search(
            [('user', '=', odoo_user.id)], limit=1)
        if connect_user:
            adapter = connect_user.first_tool('message').adapter
            if adapter in options:
                return adapter
        provider = connect_user.message_provider
        if provider:
            return provider
        if len(options) == 1:
            return options[0]
        if not options:
            raise UserError('No messaging module is installed.')
        raise UserError(
            'Several messaging modules are installed. Select a messaging '
            'provider on the Connect user (Connect > Users).')

    @api.model
    def _archives_in_filestore(self):
        """True when carrier media is archived as an Odoo filestore attachment."""
        return self.sudo().get_param('recording_storage') == 'odoo_filestore'

    @api.model
    def _get_media_auth(self, media_url):
        """Credentials for fetching provider media, or None for anonymous.

        Provider modules override this: a recording URL often needs the
        provider's own API credentials, and without them the media proxy
        silently answers 404 and the browser reports a 0-second recording.
        """
        return None

    @api.model
    def _provider_can_delete_media(self):
        """True when an installed provider can delete message media at its carrier.

        Provider modules override this. Without one the delete setting would
        do nothing, so the settings screen hides it.
        """
        return False

    @api.model
    def _is_trusted_media_url(self, media_url):
        """True if the media proxy may fetch media_url server-side.

        The URL arrives from a provider webhook, so it is untrusted input:
        fetching an arbitrary host and returning its body is an SSRF.
        Provider modules override this to admit their own media hosts;
        with no provider claiming the URL the proxy refuses it.
        """
        return False

    def _config_parameter_names(self):
        return {
            name for name, field in self._fields.items()
            # A parameter holds one value, so it cannot stand for a value per company.
            if field.store and not field.compute and not field.company_dependent and field.type in (
                'boolean', 'char', 'text', 'selection', 'integer', 'float',
            )
        }

    def _icp_key(self, param):
        return 'connect.%s' % param

    def _format_icp(self, field, value):
        if field.type == 'boolean':
            return 'True' if value else 'False'
        if value in (None, False):
            return ''
        return str(value)

    def _parse_icp(self, field, raw):
        if field.type == 'boolean':
            return raw in ('True', '1', 'true')
        if field.type == 'integer':
            return int(raw or 0)
        if field.type == 'float':
            return float(raw or 0)
        return raw

    def _read_icp(self, param):
        field = self._fields.get(param)
        if field is None or param not in self._config_parameter_names():
            return None
        icp = self.env['ir.config_parameter'].sudo()
        key = self._icp_key(param)
        if not icp.search_count([('key', '=', key)], limit=1):
            return None
        if field.groups and not self.env.su:
            allowed = any(
                self.env.user.has_group(group.strip())
                for group in field.groups.split(',')
                if group.strip() and not group.strip().startswith('!')
            )
            if not allowed:
                return False
        # get_param, not the row's value: a module that keeps secrets elsewhere
        # resolves them in get_param, and the row may only hold a reference.
        return self._parse_icp(field, icp.get_param(key) or '')

    def _sync_icp(self, vals):
        if self.env.context.get('skip_icp_sync'):
            return
        names = self._config_parameter_names().intersection(vals)
        if not names:
            return
        icp = self.env['ir.config_parameter'].sudo()
        for name in names:
            icp.set_param(self._icp_key(name), self._format_icp(
                self._fields[name], self[name]))

    @api.model
    def get_param(self, param, default=False):
        # Sudo-find the singleton so config reads do not require the caller to
        # hold connect.settings model access (the model is admin-only). Secret
        # parameters stay protected: a field carrying a ``groups=`` restriction
        # is only returned to a member of those groups (or to a sudo/internal
        # caller), never to a plain user reaching get_param over RPC.
        # ir.config_parameter wins when Settings has saved the key.
        stored = self._read_icp(param)
        if stored is not None:
            return stored
        data = self.sudo().search([])
        if not data:
            data = self.sudo().with_context(no_constrains=True).create({})
        else:
            data = data[0]
        field = self._fields.get(param)
        if field is not None and field.groups and not self.env.su:
            allowed = any(
                self.env.user.has_group(group.strip())
                for group in field.groups.split(',')
                if group.strip() and not group.strip().startswith('!')
            )
            if not allowed:
                return default
        return getattr(data, param, default)

    @api.model
    def set_param(self, param, value):
        data = self.search([])
        if not data:
            data = self.sudo().with_context(no_constrains=True).create({})
        else:
            data = data[0]
        setattr(data, param, value)

    @api.model_create_multi
    def create(self, vals_list):
        if release.version_info[0] >= 17:
            self.env.registry.clear_cache()
        else:
            self.clear_caches()
        return super(Settings, self).create(vals_list)

    def write(self, vals):
        if self.env.context.get("skip_protected_fields"):
            res = super(Settings, self).write(vals)
            self._sync_icp(vals)
            return res
        if vals.get("display_openai_api_key") and not self.sudo().openai_api_key:
            vals.update({"transcript_calls": True})
        res = super(Settings, self).write(vals)
        self._sync_icp(vals)
        changed_fields = {}
        for field_name in PROTECTED_FIELDS:
            if vals.get(field_name):
                changed_fields.update(
                    {
                        field_name.replace("display_", ""): vals.get(field_name),
                        field_name: "*" * len(vals.get(field_name)),
                    }
                )
        if changed_fields:
            self.with_context(skip_protected_fields=True).sudo().write(changed_fields)
        if release.version_info[0] >= 17:
            self.env.registry.clear_cache()
        else:
            self.clear_caches()
        return res

    @api.model
    def get_openai_client(self):
        api_key = self.sudo().get_param('openai_api_key')
        if not api_key:
            return False
        # OPENAI_PROXY is both the switch and the proxy URL. The previous
        # code gated on OPENAI_PROXY but built the client from HTTPS_PROXY,
        # so setting only the documented OPENAI_PROXY produced proxy=None
        # and traffic egressed directly.
        openai_proxy = os.environ.get('OPENAI_PROXY')
        if openai_proxy:
            client = openai.OpenAI(
                api_key=api_key, http_client=httpx.Client(proxy=openai_proxy))
        else:
            client = openai.OpenAI(api_key=api_key)
        return client

    def check_api_url(self):
        message = None
        if re.match(r"^http://", self.get_param("api_url")):
            message = "Invalid api url! Please use HTTPS instead of HTTP to ensure a secure connection!"
        if re.match(
            r"(http|https)://(localhost|127\.0\.0\.\d)(:\d+)?",
            self.get_param("api_url"),
        ):
            message = "Invalid api url! Localhost is not allowed! Please use a valid and secure domain!"
        if message:
            logger.warning(message)
        return message

    def reformat_numbers_button(self):
        for rec in self.env["res.partner"].search([]):
            rec.phone = rec._normalize_phone(rec.phone)
            rec.mobile = rec._normalize_phone(rec.mobile)

    @api.onchange("transcript_calls")
    def _require_openai_key(self):
        if not self.sudo().get_param("openai_api_key"):
            raise ValidationError("You must set OpenAI key first!")

    def action_open_system_parameters(self):
        if release.version_info[0] >= 18:
            view_mode = "list,form"
        else:
            view_mode = "tree,form"
        return {
            "type": "ir.actions.act_window",
            "name": "System Parameters",
            "res_model": "ir.config_parameter",
            "view_mode": view_mode,
            "target": "current",
            "context": {"search_default_key": "connect.api_url"},
        }
