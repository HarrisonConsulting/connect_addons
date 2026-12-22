from urllib.parse import urlsplit

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..tools.textable_client import TextableError, normalize_base_url


def public_origin(raw):
    """``https://host[:port]`` of an address, or False. A bare host is
    read as https; any other scheme, userinfo, or a missing host is refused,
    and a path, query or fragment is dropped."""
    raw = (raw or '').strip() if isinstance(raw, str) else ''
    if not raw:
        return False
    if '://' not in raw:
        raw = 'https://' + raw
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or '').lower()
    if parts.scheme != 'https' or not host or '@' in parts.netloc:
        return False
    return 'https://%s%s' % (host, ':%d' % port if port and port != 443 else '')


class ConnectSettings(models.Model):
    _inherit = 'connect.settings'

    # Not secrets, but they decide where per-number credentials are sent:
    # system administrators only.
    textable_base_url = fields.Char(
        string='Textable Base URL', groups='base.group_system',
        help='The Textable tenant your provider runs, https://<label>.textable.app. '
             'Per-number credentials are sent only to this host; it is '
             'checked again before every request.')
    textable_organization_id = fields.Char(
        string='Textable Organization ID', groups='base.group_system',
        help='TextableOrganizationID that every relay webhook payload must '
             'carry. Relay posts are refused while it is empty.')

    textable_provider_name = fields.Char(
        string='Your provider',
        help='The company that runs your Textable tenant. Set up a number names it beside its plain words. '
             'Leave empty and it names no one.')
    textable_provider_url = fields.Char(
        string='Their website',
        help="Your provider's web address, shown as a link beside their name. Shown only when a name is entered.")

    @api.constrains('textable_base_url')
    def _check_textable_base_url(self):
        for rec in self.sudo():
            if not rec.textable_base_url:
                continue
            try:
                normalize_base_url(rec.textable_base_url)
            except TextableError as exc:
                raise ValidationError(str(exc)) from exc

    @api.model
    def _textable_base_url(self):
        """The validated tenant URL. Checked here and not only on save:
        the value can arrive through ir.config_parameter."""
        raw = self.sudo().get_param('textable_base_url')
        try:
            return normalize_base_url(raw or '')
        except TextableError as exc:
            raise UserError(str(exc)) from exc

    @api.model
    def _textable_organization_id(self):
        return (self.sudo().get_param('textable_organization_id') or '').strip()

    def write(self, vals):
        result = super().write(vals)
        if {'textable_base_url', 'textable_organization_id'} & set(vals):
            self._textable_sync_configure_menu()
        return result

    @api.model
    def _textable_connected(self):
        """A valid tenant, a configured organization id, and an active
        approved sender whose Textable user holds a relay URL."""
        try:
            self._textable_base_url()
        except UserError:
            return False
        if not self._textable_organization_id():
            return False
        users = self.env['connect.textable.number'].sudo().search(
            [('campaign_state', '=', 'approved')]).mapped('textable_user_id')
        return bool(users) and bool(self.env['connect.textable.relay'].sudo().search_count(
            [('textable_user_id', 'in', users), ('token_hash', '!=', False)], limit=1))

    @api.model
    def _textable_sync_configure_menu(self):
        """Keep legacy setup/diagnostic menus archived; Settings owns entry."""
        for xmlid in ('menu_textable_onboarding', 'menu_connect_textable_test_message'):
            menu = self.env.ref('connect_textable.' + xmlid, raise_if_not_found=False)
            if menu and menu.sudo().active:
                menu.sudo().active = False

    @api.model
    def _textable_public_origins(self, company=None):
        """The https addresses a relay URL may be issued on, as
        ``[(origin, source)]``: the website domains of ``company`` (one or
        more companies; all when omitted), then this database's own
        addresses (connect.api_url, web.base.url). Nothing typed by hand is
        offered."""
        params = self.env['ir.config_parameter'].sudo()
        candidates = []
        if 'website' in self.env:
            domain = [('domain', '!=', False)]
            if company:
                domain.append(('company_id', 'in', company.ids))
            # Website designers may edit a website; only a domain whose website
            # a system administrator last wrote is offered for the relay.
            candidates += [(site.domain, 'website %s' % site.name)
                           for site in self.env['website'].sudo().search(domain, order='sequence, id')
                           if site.write_uid.has_group('base.group_system')]
        candidates += [(params.get_param('connect.api_url'), 'database address'),
                       (params.get_param('web.base.url'), 'database address')]
        origins = []
        for raw, source in candidates:
            origin = public_origin(raw)
            if origin and origin not in dict(origins):
                origins.append((origin, source))
        return origins

    @api.model
    def _textable_public_url(self):
        params = self.env['ir.config_parameter'].sudo()
        url = params.get_param('connect.api_url') or params.get_param('web.base.url') or ''
        return url.rstrip('/')
