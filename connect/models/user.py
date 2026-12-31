import functools
import json
import logging
import re
from datetime import timedelta

import phonenumbers

from odoo import _, fields, models, api, release
from odoo.exceptions import AccessError, UserError, ValidationError
if release.version_info[0] >= 19:
    from odoo.models import Constraint
from .settings import debug
from .routing.languages import TTS_LANGUAGES

logger = logging.getLogger(__name__)

# How long a click-to-call origin waits for its outgoing call to show up.
ORIGINATE_ORIGIN_TTL = timedelta(minutes=10)
# Numbers are compared on their trailing digits, so a missing country code or
# formatting on either side does not prevent the match.
ORIGINATE_MATCH_DIGITS = 9


class User(models.Model):
    _name = 'connect.user'
    _rec_name = 'name'
    _description = 'Connect User'
    _order = 'name'

    name = fields.Char(compute='_get_name', store=True)
    user = fields.Many2one('res.users', string='Odoo User', required=True, domain=[('share', '=', False)])
    record_calls = fields.Boolean(default=True)
    originate_origin = fields.Char(
        readonly=True, copy=False,
        help='JSON of the record the last click-to-call was started from '
             '(model, id, number, time), until the outgoing call claims it.')
    voicemail_enabled = fields.Boolean()
    voicemail_prompt = fields.Text(
        default="Hello, this is {{user.name}}. I'm unable to take your call right now. Please leave a message after the tone.")
    missed_calls_notify = fields.Boolean(default=False, help='Notify user on missed calls.')
    greeting_message = fields.Char()
    language = fields.Selection(
        selection=lambda self: self._get_language_selection(),
        default='en-US', required=True, string='Language',
        help='TTS language the telephony provider uses to speak this '
             "user's greeting message and voicemail prompt.")
    voice = fields.Char(
        help='Provider-specific TTS voice name (e.g. "Woman" for Twilio, '
             '"Polly.Joanna" for Twilio/Telnyx). Leave empty to use the '
             'provider default voice.')
    summary_prompt = fields.Char()
    active = fields.Boolean(default=True)
    # Provider modules add their key via selection_add (e.g. 'twilio',
    # 'freeswitch', 'asterisk'). When several providers are installed the
    # user picks which one handles click-to-call; with a single provider
    # the dispatcher falls back to it automatically.
    originate_provider = fields.Selection(
        selection=[], string='Click-to-call Provider',
        help='Telephony module used to originate calls for this user. '
             'Leave empty when only one telephony module is installed.')
    # Messaging counterpart of originate_provider: provider modules that
    # implement connect.message.send() add their key via selection_add
    # (e.g. 'twilio', 'bird').
    message_provider = fields.Selection(
        selection=[], string='Messaging Provider',
        help='Messaging module used to send SMS/WhatsApp for this user. '
             'Leave empty when only one messaging module is installed.')
    tool_assignment_ids = fields.One2many(
        'connect.user.tool', 'user_id',
        help='Systems this person uses. Active rows run together. '
             'The next row is the backup.',
    )

    @api.model
    def _get_phone_provider(self):
        """Provider key whose browser phone serves the current user.

        An explicit system in context wins, then the first voice system
        whose adapter is a selection key, then the stored selection or the
        only installed one. False when several are installed and nothing
        is chosen, so the phone stays offline instead of guessing.
        """
        options = self._fields['originate_provider'].get_values(self.env)
        tool_id = self.env.context.get('connect_tool_id')
        if tool_id:
            tool = self.env['connect.tool'].sudo().browse(tool_id).exists()
            if tool.adapter in options:
                return tool.adapter
        connect_user = self.sudo().search([('user', '=', self.env.user.id)], limit=1)
        if connect_user:
            adapter = connect_user.first_tool('voice').adapter
            if adapter in options:
                return adapter
        if connect_user.originate_provider:
            return connect_user.originate_provider
        return options[0] if len(options) == 1 else False

    def ordered_tools(self, use):
        """Rows for this use or both: active, then backup, then sequence, id."""
        self.ensure_one()
        rows = self.tool_assignment_ids.filtered(
            lambda row: row.use in (use, 'both'))
        return rows.sorted(key=lambda row: (
            0 if row.role == 'active' else 1, row.sequence, row.id))

    def first_tool(self, use):
        """Tool on the first ordered row, or an empty recordset."""
        self.ensure_one()
        return self.ordered_tools(use)[:1].tool_id

    def _sync_provider_mirror(self):
        """Mirror the first active system onto the stored selections.

        Assignment create, write, and unlink are the writers. The context
        flag stops that write from calling this again. sip is not a
        selection key, so it is stored as empty.
        """
        if self.env.context.get('connect_skip_provider_mirror'):
            return
        voice_values = set(self._fields['originate_provider'].get_values(self.env))
        message_values = set(self._fields['message_provider'].get_values(self.env))
        for user in self:
            voice_tool = user.ordered_tools('voice').filtered(
                lambda row: row.role == 'active')[:1].tool_id
            message_tool = user.ordered_tools('message').filtered(
                lambda row: row.role == 'active')[:1].tool_id
            voice_key = (
                voice_tool.adapter if voice_tool.adapter in voice_values else False)
            message_key = (
                message_tool.adapter if message_tool.adapter in message_values else False)
            vals = {}
            if user.originate_provider != voice_key:
                vals['originate_provider'] = voice_key
            if user.message_provider != message_key:
                vals['message_provider'] = message_key
            if vals:
                user.with_context(connect_skip_provider_mirror=True).sudo().write(vals)

    @api.model
    def dialer_suggestions(self, query):
        """Readable contacts only; phone formatting never grants record access."""
        query = (query or '').strip()[:100]
        if not query:
            return []
        partner_model = self.env['res.partner']
        terms = [('name', 'ilike', query), ('phone', 'ilike', query),
                 ('mobile', 'ilike', query)]
        # A number typed without punctuation must also find a formatted phone
        # on Community installations without phone_validation/phone_sanitized.
        numeric_query = bool(re.fullmatch(r'[+0-9().\s-]+', query))
        if numeric_query:
            digits = re.sub(r'\D', '', query)
            if digits:
                pattern = '%'.join(digits)
                terms.extend((field, 'ilike', pattern) for field in ('phone', 'mobile'))
        if 'phone_sanitized' in partner_model._fields:
            terms.append(('phone_sanitized', 'ilike', query))
        domain = ['|'] * (len(terms) - 1) + terms
        partners = partner_model.search(domain, limit=50, order='name,id')
        result = []
        # Copies of one contact read the same, so a name and number is offered once.
        seen = set()
        for partner in partners:
            for number in (partner.phone, partner.mobile):
                if not number:
                    continue
                # A national trunk prefix may disappear during E.164 conversion.
                # Match this specific source number as well as its normalized form;
                # the contact's other phone must not become a numeric suggestion.
                original_digits = re.sub(r'\D', '', number)
                number = self.normalize_dial_number(number, partner.id)
                if numeric_query and digits not in original_digits and digits not in re.sub(r'\D', '', number):
                    continue
                entry = ((partner.display_name or '').strip().casefold(), number)
                if entry not in seen:
                    seen.add(entry)
                    result.append({'key': '%s:%s' % (partner.id, number),
                                   'name': partner.display_name, 'number': number,
                                   'partner_id': partner.id})
        return result[:10]

    @api.model
    def normalize_dial_number(self, number, partner_id=False, caller=None):
        """Infer national numbers with libphonenumber; preserve extensions and SIP.

        A national number takes the country of the partner, else of the
        ``caller`` (a res.users, default the current user), else of that
        user's company.
        """
        from .res_partner import format_number
        number = (number or '').strip()
        # E.164 formatting drops extensions. Split and append the original
        # suffix so normalization cannot silently change the destination.
        extension = re.search(r'\s*(?:ext\.?\s*|x\s*|#)\d+\s*$', number, re.I)
        suffix = number[extension.start():] if extension else ''
        base = number[:extension.start()].rstrip() if extension else number
        if not re.fullmatch(r'[+0-9().\s-]+', base):
            return number
        digits = re.sub(r'\D', '', base)
        if len(digits) < 7:
            return number
        partner = self.env['res.partner'].browse(partner_id).exists() if partner_id else False
        if partner:
            partner.check_access('read')
        caller = caller or self.env.user
        country = ((partner.country_id.code if partner else False)
                   or caller.partner_id.country_id.code or caller.company_id.country_id.code)
        if base.startswith('00'):
            base = '+' + base[2:]
        return format_number(self, base, country) + suffix

    @api.model
    def text_recipient(self, number, partner=None, line=None, country=None):
        """The number a text goes to: a plus sign and digits, or an error to the person.

        A number without a country code is read in its contact's country, else in
        `country`, that of the record it is sent from. Without either, it is read
        in the company's country only when the line it is sent from has the same
        country code. Otherwise a guess could text a stranger.
        """
        number = (number or '').strip()
        national = (re.fullmatch(r'[0-9().\s-]+', number) and not number.startswith('00')
                    and len(re.sub(r'\D', '', number)) >= 7)
        if national:
            partner = partner or self.env['res.partner']
            if partner:
                partner.check_access('read')
            home = partner.country_id or partner.commercial_partner_id.sudo().country_id or country
            code = home.code if home else self._line_country_code(line, partner)
            from .res_partner import format_number
            number = format_number(self, number, code)
        else:
            number = self.normalize_dial_number(number)
        if not re.fullmatch(r'\+[0-9]+', number):
            raise ValidationError(_('Enter an international phone number: a plus sign, the country code and the number.'))
        return number

    @api.model
    def _line_country_code(self, line, partner):
        """The company's country, when the sending line has its country code."""
        code = (partner.company_id or self.env.company).sudo().country_id.code
        try:
            prefix = phonenumbers.parse(line or '', None).country_code
        except phonenumbers.NumberParseException:
            prefix = None
        if not code or phonenumbers.country_code_for_region(code) != prefix:
            raise ValidationError(_(
                'Enter this number with its country code, starting with +. '
                'Connect cannot tell which country it is in.'))
        return code

    @api.model
    def refuse_pstn_extension(self, number):
        """Refuse a PSTN number with a post-dial extension attached; return it otherwise."""
        extension = re.search(r'\s*(?:ext\.?\s*|x\s*|#)\d+\s*$', number, re.I)
        base = number[:extension.start()] if extension else number
        if extension and re.fullmatch(r'[+0-9().\s-]+', base) and len(re.sub(r'\D', '', base)) >= 7:
            raise UserError('Call the main number first, then enter the extension with the in-call keypad. '
                            'Calling a number with an extension attached is not supported.')
        return number

    @api.model
    def validate_dial_number(self, number, partner_id=False, caller=None):
        """Normalize a call destination and refuse unsupported PSTN post-dial extensions."""
        return self.refuse_pstn_extension(self.normalize_dial_number(number, partner_id, caller))

    @api.model
    def get_client_token(self, nonce=False):
        """The browser phone's credential for the current user's provider.

        Provider modules override this: they answer when _get_phone_provider()
        returns their key, otherwise they fall through to super().
        """
        return {'token': False}

    @api.model
    def _can_issue_client_token(self):
        """Whether the current user may be given a browser phone credential.

        A module that lets other people use the phone widens this for them.
        """
        user = self.env.user
        return user.has_group('connect.group_user') or user.has_group('connect.group_admin')

    @api.model
    def _softphone_scripts(self):
        """URLs of the scripts a page loads before it registers the current
        user's softphone outside the backend phone, which loads its
        transport's own.

        Provider modules override this: they answer when _get_phone_provider()
        returns their key, otherwise they fall through to super().
        """
        return []

    @api.model
    def _phone_line_identity(self, tool):
        """What makes a tool a line of its own.

        By default the adapter, so two tools on one adapter are one line. An
        adapter whose accounts are separate lines overrides this.
        """
        return tool.adapter

    def _phone_line_tools(self):
        """Tools this person can place a call on, in row order.

        A line is an active voice row on a live tool the person's companies can
        use, whose adapter is a phone provider: the same gate
        _get_phone_provider uses, so a row on any other adapter is not a line.
        """
        self.ensure_one()
        options = self._fields['originate_provider'].get_values(self.env)
        companies = self.user.company_ids
        rows = self.ordered_tools('voice').filtered(lambda row: (
            row.role == 'active'
            and row.tool_id.active
            and row.tool_id.adapter in options
            and (not row.tool_id.company_id or row.tool_id.company_id in companies)
        ))
        return rows.tool_id

    @api.model
    def get_phone_lines(self, nonce=False):
        """Everything the browser phone mounts from, one record per line.

        Fewer than two identities means one get_client_token with no context,
        the call a person with one line has always made. A line's provider is
        resolved under the same context as its mint and sits beside token_data,
        never inside it. A line with no credential and no bridge media is
        dropped. A mint that fails costs only its own line, which stays in the
        list with the reason as its `unavailable`, so that the person's choice
        of it can refuse in words. A person with no connect.user has no line to
        keep, and neither does a person whose only line is on a provider that
        says so in _failed_mint_keeps_the_line. A line minted under a tool says
        so in `mint_tool_id`, and every later mint for it repeats that tool, even
        if it is the only line left.
        """
        self._check_phone_line_context()
        connect_user = self.sudo().search([('user', '=', self.env.user.id)], limit=1)
        by_identity = {}
        if connect_user:
            for tool in connect_user._phone_line_tools():
                by_identity.setdefault(self._phone_line_identity(tool), tool)
        if len(by_identity) < 2:
            key, tool = next(iter(by_identity.items()), ('', self.env['connect.tool']))
            candidates = [(key, tool, self)]
        else:
            candidates = [
                (key, tool, self.with_context(connect_tool_id=tool.id))
                for key, tool in by_identity.items()
            ]
        lines = []
        errors = []
        for key, tool, scoped in candidates:
            failure = False
            try:
                with self.env.cr.savepoint():
                    token_data = scoped.get_client_token(nonce)
                    provider = scoped._get_phone_provider()
            except Exception as error:
                logger.warning(
                    'No phone credential for user %s on tool %s: %s',
                    self.env.user.id, tool.id, type(error).__name__)
                failure = 'Could not get a credential for a phone line.'
                token_data = {}
                provider = tool.adapter or scoped._get_phone_provider()
            if token_data.get('error'):
                failure = token_data['error']
            if failure:
                errors.append(failure)
            media = token_data.get('media') or 'browser'
            if not (token_data.get('token') or token_data.get('password') or media == 'bridge'):
                keep = failure and connect_user and (
                    scoped.env.context.get('connect_tool_id')
                    or self._failed_mint_keeps_the_line(provider))
                if not keep:
                    continue
                token_data = {}
            else:
                failure = False
            # With no context, the first row can name another adapter than the
            # projected tool, and then this line is not that tool.
            if tool.adapter != provider:
                key, tool = provider or '', self.env['connect.tool']
            line = {
                'key': key,
                'tool_id': tool.id,
                'label': token_data.get('label') or tool.name or '',
                'provider': provider,
                'media': media,
                'token_data': token_data,
                'capabilities': self.env['connect.channel'].softphone_capabilities(provider),
                'caller_ids': token_data.get('caller_ids') or [],
            }
            mint_tool_id = scoped.env.context.get('connect_tool_id')
            if mint_tool_id:
                line['mint_tool_id'] = mint_tool_id
            if failure:
                line['unavailable'] = failure
            lines.append(line)
        return {'lines': lines, 'error': errors[0] if errors else False}

    @api.model
    def _failed_mint_keeps_the_line(self, provider):
        """Whether a person's only line stays, with the reason, when its mint fails.

        Among several lines a failed one always stays. A provider overrides this
        if a person with one line on it has no phone when the mint fails, so that
        they see what they always have.
        """
        return True

    @api.model
    def _check_phone_line_context(self):
        """Refuse a caller naming a tool they do not hold as a line.

        A mint under a tool's context answers for that tool's line. With no such
        context the caller's own rows decide and this has nothing to say, and code
        running as superuser brings its own authority.
        """
        tool_id = self.env.context.get('connect_tool_id')
        if self.env.su or not tool_id:
            return
        tool = self.env['connect.tool'].sudo().browse(tool_id).exists()
        connect_user = self.sudo().search([('user', '=', self.env.user.id)], limit=1)
        if not connect_user or tool not in connect_user._phone_line_tools():
            raise AccessError('This line is not assigned to you.')

    def _register_hook(self):
        """Fence every mint, whichever provider's override answers it.

        Provider overrides answer without reaching this class and some run as
        superuser inside, so the composed method is wrapped once per registry:
        the technique connect.settings uses for originate_call.
        """
        res = super()._register_hook()
        cls = type(self)
        original = cls.get_client_token
        if getattr(original, '_connect_checks_line', False):
            return res

        @functools.wraps(original)
        def get_client_token(self, *args, **kwargs):
            self._check_phone_line_context()
            return original(self, *args, **kwargs)

        get_client_token._connect_checks_line = True
        cls.get_client_token = get_client_token
        return res

    @api.model
    def update_presence(self, status):
        """The softphone reports presence through this on every state change.

        Core stores no presence, so this is a no-op. A module that keeps
        presence overrides it.
        """
        return True

    if release.version_info[0] >= 19:
        _user_uniq = Constraint('UNIQUE("user")', 'This Odoo user account is already defined!')
    else:
        _sql_constraints = [
            ('user_uniq', 'UNIQUE("user")', 'This Odoo user account is already defined!'),
        ]

    @api.depends('user', 'user.name')
    def _get_name(self):
        for rec in self:
            rec.name = rec.user.name if rec.user else ''

    @api.model
    def _get_language_selection(self):
        return list(TTS_LANGUAGES)

    @api.model
    def _pbx_number_fields(self):
        """Names of Char fields on connect.user holding a provider extension
        number. Provider modules append their field (e.g.
        'twilio_exten_number', 'freeswitch_exten_number',
        'asterisk_exten_number')."""
        return []

    def get_pbx_number(self):
        """First non-empty provider extension number of this user."""
        self.ensure_one()
        for field_name in self._pbx_number_fields():
            number = self[field_name]
            if number:
                return number
        return ''

    def manage_group(self, action='add'):
        attribute_name = 'user_ids' if release.version_info[0] >= 19 else 'users'
        # Adjusting res.groups membership is an internal side-effect of
        # connect.user CRUD (already gated by connect.group_admin on the
        # model ACL). Use sudo so a Connect admin who is not also an Odoo
        # system administrator can still create/remove connect.users.
        #
        # Iterate: write() calls this on whatever recordset it was given, so
        # editing two PBX users at once used to reach has_group() with a
        # multi-record self and raise "Expected singleton".
        for rec in self:
            if not rec.user:
                continue
            if (rec.user.has_group('base.group_system')
                    and rec.user.has_group('base.group_erp_manager')):
                group = self.env.ref('connect.group_admin').sudo()
            else:
                group = self.env.ref('connect.group_user').sudo()
            if action == 'add':
                group.write({attribute_name: [(4, rec.user.id)]})
            else:
                group.with_context(install_mode=True).write(
                    {attribute_name: [(3, rec.user.id)]})

    @api.model_create_multi
    def create(self, vals_list):
        recs = super().create(vals_list)
        for connect_user in recs:
            connect_user.manage_group()
        if recs and not self.env.context.get('no_clear_cache'):
            if release.version_info[0] >= 20:
                self.env.transaction.invalidate_ormcache()
            elif release.version_info[0] >= 17:
                self.env.registry.clear_cache()
            else:
                self.clear_caches()
        return recs

    def unlink(self):
        for rec in self:
            rec.manage_group('remove')
        res = super(User, self).unlink()
        if res and not self.env.context.get('no_clear_cache'):
            if release.version_info[0] >= 20:
                self.env.transaction.invalidate_ormcache()
            elif release.version_info[0] >= 17:
                self.env.registry.clear_cache()
            else:
                self.clear_caches()
        return res

    def write(self, vals):
        if 'user' in vals.keys():
            self.manage_group('remove')
        res = super().write(vals)
        self.manage_group()
        if res and not self.env.context.get('no_clear_cache'):
            if release.version_info[0] >= 20:
                self.env.transaction.invalidate_ormcache()
            elif release.version_info[0] >= 17:
                self.env.registry.clear_cache()
            else:
                self.clear_caches()
        return res

    @api.model
    def _directory_hidden_numbers(self):
        """Provider number field -> Connect user IDs withheld from the directory."""
        return {}

    @api.model
    def _directory_read(self, number_fields, query, *, limit, exact=False, extra_fields=()):
        hidden = self._directory_hidden_numbers()
        terms = [] if exact else [[('name', 'ilike', query)]]
        for field in number_fields:
            term = [(field, '=', query)] if exact else [(field, '=ilike', '%{}%'.format(query))]
            if hidden.get(field):
                # Filtering only the payload would still confirm a guessed number.
                term = ['&', ('id', 'not in', list(hidden[field]))] + term
            terms.append(term)
        domain = ['|'] * (len(terms) - 1) + [part for term in terms for part in term]
        records = self.sudo().search_read(
            domain, ['id', 'name', 'user'] + number_fields + list(extra_fields),
            order='name asc', limit=limit)
        visible = []
        for row in records:
            restricted = False
            for field, ids in hidden.items():
                if row['id'] in ids:
                    row[field] = False
                    restricted = True
            if not restricted or any(row.get(field) for field in number_fields):
                visible.append(row)
        return visible

    @api.model
    def get_user_by_exten_number(self, search_query):
        has_group = self.env.user.has_group
        if not any([has_group('connect.group_user'), has_group('connect.group_admin')]):
            raise ValidationError('Only Connect users can search other Connect users!')
        number_fields = self._pbx_number_fields()
        if not number_fields:
            return False
        user = self._directory_read(number_fields, search_query, limit=1, exact=True)
        if not user:
            return False
        # Keep the historical key used by the transfer widget.
        user[0]['exten_number'] = next(
            (user[0][f] for f in number_fields if user[0].get(f)), '')
        # The colleague's contact. Every res.users has one, and it is the
        # record a caller actually wants when they ask to open the person on
        # the other end -- the user record is an account, the partner is the
        # person.
        record = self.sudo().browse(user[0]['id'])
        user[0]['partner_id'] = record.user.partner_id.id or False
        return user[0]

    @api.model
    def search_directory(self, search_query, limit=10):
        """Colleagues a Connect user may dial, by name or extension.

        The `rule_connect_user_own` record rule deliberately keeps a Connect
        user out of every other connect.user record, and rightly so: provider
        modules hang credentials off this model (connect_twilio adds
        `password`, `username` and `sid`). A softphone still has to let
        someone dial a colleague, so this runs sudo and hand-picks the only
        two things a directory needs -- who they are and what to dial.
        Nothing else leaves the model, and the record rule is untouched.

        Returns a list of {id, name, user_id, exten_number}; provider
        extension fields come from `_pbx_number_fields()`, so a database with
        several providers installed resolves whichever one the colleague has.
        A module that keeps presence adds presence_status to the model, and then
        each entry carries it too.
        """
        has_group = self.env.user.has_group
        if not any([has_group('connect.group_user'), has_group('connect.group_admin')]):
            raise ValidationError('Only Connect users can search other Connect users!')
        query = (search_query or '').strip()
        if not query:
            return []
        number_fields = self._pbx_number_fields()
        presence_fields = ['presence_status'] if 'presence_status' in self._fields else []
        records = self._directory_read(number_fields, query, limit=limit, extra_fields=presence_fields)
        return [
            {
                'id': record['id'],
                'name': record['name'],
                'user_id': record['user'][0] if record['user'] else False,
                'exten_number': next(
                    (record[field_name] for field_name in number_fields
                     if record.get(field_name)), ''),
                **{field_name: record[field_name] for field_name in presence_fields},
            }
            for record in records
        ]

    @api.model
    def get_user_by_uri(self, userinfo):
        """Lookup connect.user by SIP/client URI. No-op in core; overridden by provider modules."""
        return self.env['connect.user']

    def _on_voicemail(self, request):
        """Hook called as the caller is sent to this user's voicemail."""

    def _set_originate_origin(self, payload):
        """Store (or clear) the pending click-to-call origin.

        Written with SQL on purpose: connect.user.write() clears the whole
        registry cache and runs provider sync hooks, which a click-to-call
        must not trigger.
        """
        self.ensure_one()
        self.env.cr.execute(
            "UPDATE connect_user SET originate_origin = %s WHERE id = %s",
            (json.dumps(payload) if payload else None, self.id),
        )
        self.invalidate_recordset(['originate_origin'])

    @api.model
    def _originate_digits(self, number):
        return re.sub(r'\D', '', number or '')[-ORIGINATE_MATCH_DIGITS:]

    def _pop_originate_origin(self, number):
        """Return {'model', 'res_id'} if the pending origin belongs to a call
        to ``number`` started recently, and clear it."""
        self.ensure_one()
        if not self.originate_origin:
            return None
        try:
            pending = json.loads(self.originate_origin)
            started = fields.Datetime.to_datetime(pending['at'])
        except (ValueError, KeyError, TypeError):
            self._set_originate_origin(None)
            return None
        if fields.Datetime.now() - started > ORIGINATE_ORIGIN_TTL:
            self._set_originate_origin(None)
            return None
        digits = self._originate_digits(number)
        if not digits or digits != pending.get('number'):
            return None
        self._set_originate_origin(None)
        return {'model': pending.get('model'), 'res_id': pending.get('res_id')}
