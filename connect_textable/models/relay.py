import hashlib
import hmac
import json
import logging
import secrets
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from .settings import public_origin

_logger = logging.getLogger(__name__)

RELAY_ROUTE_PREFIX = '/textable/webhook/relay/'
DISCOVERY_WINDOW = timedelta(minutes=10)
DISCOVERY_CONFIRM_WINDOW = timedelta(minutes=30)


def relay_token_hash(token):
    return hashlib.sha256((token or '').encode()).hexdigest()


def discovery_key(from_number, to_number, body):
    """sha256 of the verification text and the two numbers it travels
    between, with any leading + dropped so either spelling matches."""
    data = [(from_number or '').lstrip('+'), (to_number or '').lstrip('+'), body or '']
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


class TextableRelay(models.Model):
    """One relay webhook secret per Textable user.

    Textable POSTs to the relayWebhook of the user a message is sent or
    received for (spec 5.29.16, x-webhooks.relayWebhook, spec.json:2862-2865),
    so every Textable user has its own URL. Only the sha256 of its path
    token is kept, and a post is accepted only for the Textable user its
    token was issued to: one user's URL cannot speak for another's numbers.
    """
    _name = 'connect.textable.relay'
    _description = 'Textable Relay Webhook Secret'
    _order = 'textable_user_id'
    _rec_name = 'textable_user_id'

    textable_user_id = fields.Char(
        string='Textable User ID', required=True, readonly=True, index=True,
        help='The Textable user whose Relay Webhook carries this secret.')
    token_hash = fields.Char(
        groups='base.group_system', readonly=True, copy=False,
        help='sha256 of the relay path token. The token itself is shown once, '
             'when it is rotated, and never stored.')
    rotated_at = fields.Datetime(
        string='Rotated', readonly=True, copy=False,
        help='When this relay secret was last rotated.')
    public_origin = fields.Char(
        string='Issued On', readonly=True, copy=False,
        help='The public address (scheme and host, no token) the current '
             'relay URL was issued on.')
    discovery_until = fields.Datetime(
        groups='base.group_system', readonly=True, copy=False,
        help='Until then, while no organization id is configured, the echo '
             'of one verification text may name the organization id.')
    discovery_key = fields.Char(
        groups='base.group_system', readonly=True, copy=False,
        help='sha256 of the awaited verification text, its sender and its '
             'recipient. Cleared when its echo arrives.')
    discovered_organization = fields.Char(
        string='Observed Organization ID', groups='base.group_system',
        readonly=True, copy=False,
        help='TextableOrganizationID carried by the echo of the verification '
             'text, awaiting an administrator\'s confirmation.')
    discovered_at = fields.Datetime(
        groups='base.group_system', readonly=True, copy=False,
        help='When the echo of the verification text arrived.')

    _textable_user_unique = models.Constraint(
        'UNIQUE(textable_user_id)',
        'This Textable user already has a relay secret.',
    )

    @api.model
    def _textable_match_token(self, token):
        """Return (whether any secret is configured, the relay whose hash
        matches ``token``). Every configured hash is compared in constant
        time; the token is never looked up by value."""
        presented = relay_token_hash(token)
        relays = self.sudo().search([('token_hash', '!=', False)])
        match = self.browse()
        for relay in relays:
            if hmac.compare_digest(presented, relay.token_hash):
                match = relay
        return bool(relays), match

    @api.model
    def _textable_rotate(self, textable_user_id, origin=None):
        """Mint a new path token for one Textable user, keep only its
        sha256, and return the full relay URL. The old URL of that user stops
        working at once; other users' URLs are untouched.

        ``origin`` is one of ``connect.settings._textable_public_origins()``;
        without it the URL is issued on the database's public URL."""
        if not self.env.is_system():
            raise AccessError('Only system administrators can rotate a Textable relay secret.')
        textable_user_id = (textable_user_id or '').strip()
        if not textable_user_id:
            raise UserError('The number has no Textable user id.')
        Settings = self.env['connect.settings']
        if origin:
            if origin not in dict(Settings._textable_public_origins()):
                raise UserError('Pick one of the listed addresses for the relay URL.')
            base = origin
        else:
            base = Settings._textable_public_url()
        if not base.startswith('https://'):
            raise UserError(
                'The public URL of this database (connect.api_url or '
                'web.base.url) must use https before a relay URL is issued.')
        token = secrets.token_urlsafe(32)
        Relay = self.sudo()
        relay = Relay.search([('textable_user_id', '=', textable_user_id)], limit=1)
        if not relay:
            relay = Relay.create({'textable_user_id': textable_user_id})
        relay.write({
            'token_hash': relay_token_hash(token),
            'rotated_at': fields.Datetime.now(),
            'public_origin': public_origin(base) or False,
        })
        Settings._textable_sync_configure_menu()
        # The URL carries the token: it is returned, never logged.
        _logger.info(
            'Textable relay secret of Textable user %s rotated by user %s',
            textable_user_id, self.env.uid)
        return base + RELAY_ROUTE_PREFIX + token

    @api.model
    def _textable_open_discovery(self, textable_user_id, key):
        """Await the echo of one verification text on the relay of
        ``textable_user_id``. Committed at once on its own cursor: the echo
        arrives on another request, usually while the send is in flight."""
        if not self.env.is_system():
            raise AccessError('Only system administrators can verify a Textable relay.')
        with self.env.registry.cursor() as cr:
            Relay = self.with_env(self.env(cr=cr, su=True))
            relay = Relay.search([('textable_user_id', '=', textable_user_id),
                                  ('token_hash', '!=', False)], limit=1)
            if not relay:
                raise UserError(
                    'This Textable user has no relay URL. Rotate it on the number, '
                    'install it in Textable as a Message Relay, then verify.')
            relay.write({
                'discovery_until': fields.Datetime.now() + DISCOVERY_WINDOW,
                'discovery_key': key,
                'discovered_organization': False,
                'discovered_at': False,
            })
        _logger.info('Textable relay of Textable user %s awaits a verification echo, '
                     'opened by user %s', textable_user_id, self.env.uid)

    @api.model
    def _textable_close_discovery(self, textable_user_id):
        """Stop awaiting an echo, on its own cursor like the opening: the
        caller's snapshot predates that commit, so writing the row there
        would fail to serialize."""
        with self.env.registry.cursor() as cr:
            self.with_env(self.env(cr=cr, su=True)).search(
                [('textable_user_id', '=', textable_user_id)]).write(
                {'discovery_until': False, 'discovery_key': False})

    def _textable_take_discovery(self, organization, from_number, to_number, body):
        """Keep ``organization`` when this post is the awaited echo, and
        report whether it was. The key is spent on first match."""
        self.ensure_one()
        relay = self.sudo()
        if (not relay.discovery_key or not relay.discovery_until
                or relay.discovery_until < fields.Datetime.now()
                or not hmac.compare_digest(
                    relay.discovery_key, discovery_key(from_number, to_number, body))):
            return False
        relay.write({
            'discovery_until': False,
            'discovery_key': False,
            'discovered_organization': organization,
            'discovered_at': fields.Datetime.now(),
        })
        return True

    def _textable_observed_organization(self):
        """The organization id the echo named, while it is fresh enough to confirm."""
        self.ensure_one()
        relay = self.sudo()
        if (relay.discovered_organization and relay.discovered_at
                and relay.discovered_at + DISCOVERY_CONFIRM_WINDOW >= fields.Datetime.now()):
            return relay.discovered_organization
        return False
