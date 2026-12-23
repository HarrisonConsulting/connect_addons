# -*- coding: utf-8 -*-

import logging
import re
from urllib.parse import urljoin
from odoo import _, fields, models, api
from odoo.exceptions import ValidationError
from odoo.addons.connect.models.settings import debug, format_connect_response

logger = logging.getLogger(__name__)


class OriginationURI(models.Model):
    _name = 'connect.byoc_origination_uri'
    _description = 'BYOC Origination URI'
    _rec_name = 'target'
    _order = 'priority'

    sid = fields.Char(help='Identifier Twilio gave the origination address.')
    byoc = fields.Many2one('connect.byoc', required=True, ondelete='cascade',
        help='Trunk this origination address belongs to.')
    target = fields.Char(required=True, help='SIP address Twilio sends incoming calls to.')
    priority = fields.Integer(required=True, default=10,
                              help='Determines order of preference. Lower numbers = higher priority')
    weight = fields.Integer(required=True, default=10,
                            help='Used only when multiple targets share the same priority. Distributes calls proportionally among them.')
    enabled = fields.Boolean(default=True,
        help='Whether this target is active on the carrier. A disabled target is kept but not dialed.')

    @api.model_create_multi
    def create(self, vals_list):
        res = super(OriginationURI, self).create(vals_list)
        if self.env.context.get('skip_twilio_sync'):
            return res
        for rec in res:
            rec.create_twilio_target()
        return res

    def create_twilio_target(self, client=None):
        self.ensure_one()
        if not client:
            client = self.env["connect.settings"].get_client()
        # Always send priority/weight/enabled: the Odoo fields are required
        # with defaults, so omitting them would let carrier-side defaults
        # diverge.
        target = client.voice.v1.connection_policies(
            self.byoc.connection_policy_sid).targets.create(
                target=self.target,
                priority=self.priority,
                weight=self.weight,
                enabled=self.enabled,
            )
        self.with_context(skip_twilio_sync=True).write({'sid': target.sid})

    def update_twilio_target(self, client=None):
        self.ensure_one()
        if not client:
            client = self.env["connect.settings"].get_client()
        try:
            client.voice.v1.connection_policies(
                self.byoc.connection_policy_sid).targets(self.sid).update(
                    target=self.target,
                    priority=self.priority,
                    weight=self.weight,
                    enabled=self.enabled,
                )
        except Exception as e:
            if 'was not found' in str(e):
                raise ValidationError(_('Target not found in Twilio!'))
            else:
                raise

    def unlink(self):
        to_delete = {}
        for rec in self:
            to_delete[rec.sid] = rec.byoc
        res = super(OriginationURI, self).unlink()
        if self.env.context.get('skip_twilio_sync'):
            return res
        client = self.env["connect.settings"].get_client()
        for sid, byoc in to_delete.items():
            try:
                client.voice.v1.connection_policies(byoc.connection_policy_sid).targets(sid).delete()
            except Exception as e:
                if 'was not found' in str(e):
                    logger.warning('Target was not found in Twilio, deleting from Odoo.')
                else:
                    raise
        return res

    def write(self, vals):
        res = super(OriginationURI, self).write(vals)
        if self.env.context.get('skip_twilio_sync'):
            return res
        for rec in self:
            rec.update_twilio_target()
        return res

    @api.constrains('target')
    def _check_uri(self):
        for rec in self:
            if rec.target and not any([rec.target.startswith('sip:'), rec.target.startswith('sips:')]):
                raise ValidationError(_('SIP URI target must start with sip: or sips:'))


class BYOC(models.Model):
    _name = "connect.byoc"
    _description = "BYOC"
    _rec_name = "friendly_name"

    sid = fields.Char(help='Identifier Twilio gave the trunk.')
    friendly_name = fields.Char("Name", required=True, help='Name the trunk is listed under.')
    origination_uri = fields.Char(required=False, string="Origination URI",
        help='Single origination address of older trunks; the list of origination addresses replaces it.') # TODO: Remove after 1.0.3 upgrade.
    origination_uris = fields.One2many('connect.byoc_origination_uri', 'byoc', string='Origination URIs',
        help="SIP addresses Twilio sends this trunk's incoming calls to.")
    voice_url = fields.Char(compute="_get_urls",
        help='Address Twilio asks for instructions when a call arrives on the trunk.')
    voice_fallback_url = fields.Char(compute="_get_urls",
        help='Address Twilio asks when the voice address fails.')
    voice_status_url = fields.Char(compute="_get_urls", help='Address Twilio reports call status to.')
    connection_policy_sid = fields.Char(help='Identifier of the Twilio connection policy for the trunk.')
    app = fields.Many2one("connect.twilio.twiml", ondelete="restrict",
        help='Twilio application that answers calls on the trunk.')
    domain_name = fields.Char(compute='_get_byoc_domain', help='SIP domain the trunk uses.')
    domain = fields.Many2one('connect.twilio.domain', compute='_get_byoc_domain',
        help='Twilio SIP domain the trunk uses.')
    sip_credential_sid = fields.Char(help='Identifier of the SIP credential Twilio holds for the trunk.')
    sip_username = fields.Char('SIP Username',
        help='User name the carrier uses to authenticate on the trunk.')
    sip_password = fields.Char('SIP password', help='Password the carrier uses to authenticate on the trunk.')
    default_callerid = fields.Many2one('connect.twilio.outgoing_callerid', ondelete='set null',
        help='Caller ID used on calls that leave through the trunk.')
    cnam_lookup_enabled = fields.Boolean('CNAM Lookup',
        help='Look up the caller name (CNAM) for inbound calls on this trunk.')

    def _get_urls(self):
        api_url = self.env['connect.settings'].get_param('api_url')
        fallback_url = self.env['connect.settings'].get_param('api_fallback_url')
        for rec in self:
            if rec.app:
                rec.voice_status_url = rec.app.voice_status_url
                rec.voice_url = rec.app.voice_url
                rec.voice_fallback_url = rec.app.voice_fallback_url
            else:
                rec.voice_status_url = urljoin(api_url, 'twilio/webhook/callstatus')
                rec.voice_url = urljoin(api_url, 'twilio/webhook/number')
                if fallback_url:
                    rec.voice_fallback_url = urljoin(fallback_url, 'twilio/webhook/number')
                else:
                    rec.voice_fallback_url = ''

    def _get_byoc_domain(self):
        for rec in self:
            domain = self.env['connect.twilio.domain'].search([('byoc', '=', rec.id)], limit=1)
            rec.domain_name = domain.domain_name
            rec.domain = domain

    def unlink(self):
        self.env['connect.twilio.domain'].search([('byoc', 'in', self.ids)])._check_no_people()
        for rec in self:
            client = self.env["connect.settings"].get_client()
            # Delete the BYOC trunk in Twilio.
            try:
                client.voice.v1.byoc_trunks(rec.sid).delete()
                # Delete connection_policy resource.
                if rec.connection_policy_sid:
                    client.voice.v1.connection_policies(rec.connection_policy_sid).delete()
            except Exception as e:
                if 'not found' in str(e):
                    # Does not exist in Twilio, ignore and unlink
                    pass
                else:
                    raise
        # Unlink BYOC domain.
        self.env['connect.twilio.domain'].search(
            [('byoc', '=', rec.id)]).with_context(force_delete=True).unlink()
        res = super(BYOC, self).unlink()
        return res

    def write(self, vals):
        self.ensure_one() # We do not support updating of multiple records.
        if self.env.context.get("skip_twilio_sync"):
            return super(BYOC, self).write(vals)
        if vals.get('sip_username') and self.sip_username:
            raise ValidationError(_('You cannot change SIP username!'))
        sip_password = False
        if vals.get('sip_password'):
            sip_password = vals['sip_password']
            # Replace password to '*'
            vals['sip_password'] = '*' * len(sip_password)
        res = super(BYOC, self).write(vals)
        # Now let's work with SIP account
        if sip_password and not vals.get('sip_username'):
            # Password change
            self._update_sip_password(sip_password)
        elif sip_password and vals.get('sip_username'):
            # New SIP account
            self._create_sip_account(vals['sip_username'], sip_password)
        return res

    def _update_sip_password(self, password):
        self.ensure_one()
        try:
            client = self.env['connect.settings'].get_client()
            credential = client.sip.credential_lists(
                self.domain.cred_list_sid).credentials(self.sip_credential_sid).update(password=password)
        except Exception as e:
            if 'A strong password is required.' in str(e):
                msg = 'A strong password is required. It must have a minimum length of 12, at least one number, uppercase char and lowercase character.'
                raise ValidationError(msg)
            else:
                raise ValidationError(str(e))

    def _create_sip_account(self, username, password, client=None):
        self.ensure_one()
        try:
            client = client or self.env['connect.settings'].get_client()
            credential = client.sip.credential_lists(
                self.domain.cred_list_sid).credentials.create(
                    username=username, password=password)
            if not credential:
                raise ValidationError(_('Cannot create a SIP account!'))
            self.with_context(skip_twilio_sync=True).write({
                'sip_credential_sid': credential.sid
            })
        except Exception as e:
            if 'A strong password is required' in str(e):
                msg = 'A strong password is required. It must have a minimum length of 12, at least one number, uppercase char and lowercase character.'
                raise ValidationError(msg)
            else:
                raise ValidationError(str(e))

    @api.model_create_multi
    def create(self, vals_list):
        if self.env.context.get("skip_twilio_sync"):
            return super(BYOC, self).create(vals_list)
        recs = super(BYOC, self).create(vals_list)
        client = self.env["connect.settings"].get_client()
        for rec in recs:
            # Get main domain
            main_domain = self.env['connect.twilio.domain'].search([('byoc', '=', False)])[0]
            # Create a new domain
            self.env['connect.twilio.domain'].create({
                'friendly_name': main_domain.friendly_name + ' BYOC {}'.format(rec.id),
                'subdomain': main_domain.subdomain + '-byoc-{}'.format(rec.id),
                'byoc': rec.id,
            })
            rec.create_twilio_byoc(client)
        return recs

    def create_twilio_byoc(self, client):
        self.ensure_one()
        policies = {
            p.friendly_name: p
            for p in client.voice.v1.connection_policies.list()
        }
        policy = policies.get(self.friendly_name)
        if not policy:
            policy = client.voice.v1.connection_policies.create(
                friendly_name=self.friendly_name)
        # The BYOC chain links three resources by SID (connection policy ->
        # BYOC trunk -> SIP domain), all on the Twilio Voice v1 API. A
        # provider or REST API Host that does not implement Voice v1 returns
        # no SID here, and passing an empty connection_policy_sid into the
        # trunk surfaces later as an opaque foreign-key style rejection.
        # Fail fast at the real cause instead.
        if not getattr(policy, 'sid', None):
            raise ValidationError(
                _('Carrier returned no ConnectionPolicy SID. The voice provider '
                'or configured REST API Host may not implement the Twilio '
                'Voice v1 API (ConnectionPolicies) required for BYOC.')
            )
        self.with_context(skip_twilio_sync=True).write(
            {'connection_policy_sid': policy.sid})
        self._reconcile_policy_targets(client)
        trunks = {t.friendly_name: t for t in client.voice.v1.byoc_trunks.list()}
        trunk = trunks.get(self.friendly_name)
        if trunk:
            self.with_context(skip_twilio_sync=True).write({'sid': trunk.sid})
            self.update_twilio_byoc(client)
        else:
            trunk = client.voice.v1.byoc_trunks.create(
                friendly_name=self.friendly_name,
                connection_policy_sid=policy.sid,
                from_domain_sid=self.domain.sid or None,
                voice_url=self.voice_url,
                voice_fallback_url=self.voice_fallback_url,
                status_callback_url=self.voice_status_url,
                cnam_lookup_enabled=self.cnam_lookup_enabled,
            )
            if not getattr(trunk, 'sid', None):
                raise ValidationError(
                    _('Carrier returned no BYOC Trunk SID. The voice provider '
                    'or configured REST API Host may not implement the Twilio '
                    'Voice v1 API (ByocTrunks) required for BYOC.')
                )
            self.with_context(skip_twilio_sync=True).write({'sid': trunk.sid})
        if self.domain.sid:
            # Re-point the SIP domain at the trunk: without this inbound
            # calls on the target account never route through BYOC.
            client.sip.domains(self.domain.sid).update(byoc_trunk_sid=self.sid)

    def _reconcile_policy_targets(self, client):
        self.ensure_one()
        # Targets carry no friendly_name; the URI itself is the natural key.
        existing = {
            t.target: t
            for t in client.voice.v1.connection_policies(
                self.connection_policy_sid).targets.list()
        }
        for rec in self.origination_uris:
            match = existing.get(rec.target)
            if match:
                rec.with_context(skip_twilio_sync=True).write({'sid': match.sid})
                rec.update_twilio_target(client)
            else:
                rec.create_twilio_target(client)

    def _reconcile_sip_credential(self, client):
        self.ensure_one()
        if not (self.sip_username and self.domain.cred_list_sid):
            return False
        credentials = client.sip.credential_lists(
            self.domain.cred_list_sid).credentials.list()
        for credential in credentials:
            if credential.username == self.sip_username:
                self.with_context(skip_twilio_sync=True).write(
                    {'sip_credential_sid': credential.sid})
                # Never rotate an existing credential on re-run: the carrier
                # already registers with the working password and the original
                # is stored masked, so rotation would silently break it.
                return False
        password = self.env['connect.user'].generate_twilio_password()
        self._create_sip_account(self.sip_username, password, client=client)
        self.with_context(skip_twilio_sync=True).write(
            {'sip_password': '*' * len(password)})
        return password

    def _import_policy_targets(self, client):
        """Pull this trunk's connection-policy targets from Twilio into
        origination_uris, so a console-adopted trunk (sync(), not
        create_twilio_byoc()) carries real routing when later migrated —
        create_twilio_byoc() rebuilds the destination policy FROM
        origination_uris, so an empty set here means the migrated trunk
        routes nowhere."""
        self.ensure_one()
        if not self.connection_policy_sid:
            return
        targets = client.voice.v1.connection_policies(
            self.connection_policy_sid).targets.list()
        existing = {rec.target: rec for rec in self.origination_uris}
        for target in targets:
            rec = existing.get(target.target)
            vals = {
                'sid': target.sid,
                'priority': target.priority or 10,
                'weight': target.weight or 10,
                'enabled': target.enabled if target.enabled is not None else True,
            }
            if rec:
                rec.with_context(skip_twilio_sync=True).write(vals)
            else:
                self.env['connect.byoc_origination_uri'].with_context(
                    skip_twilio_sync=True).create(
                        dict(vals, byoc=self.id, target=target.target))

    def _import_byoc_domain(self, client, trunk):
        """Best-effort link to an existing connect.twilio.domain by name, so a
        console-adopted trunk's from_domain_sid survives a later migration
        (create_twilio_byoc() sends self.domain.sid, which is empty without
        this). Never creates a domain record — only links one that's already
        being synced independently — so this can't invent SIP domains as a
        side effect of a routine trunk scan."""
        self.ensure_one()
        from_domain_sid = getattr(trunk, 'from_domain_sid', None)
        if not from_domain_sid or self.domain:
            return
        try:
            twilio_domain = client.sip.domains(from_domain_sid).fetch()
        except Exception:
            debug(self, 'Could not fetch BYOC trunk {}\'s SIP domain {} for '
                  'linking.'.format(self.friendly_name, from_domain_sid),
                  level='warning')
            return
        domain = self.env['connect.twilio.domain'].search(
            [('domain_name', '=', twilio_domain.domain_name)], limit=1)
        if domain and not domain.byoc:
            domain.with_context(skip_twilio_sync=True).write({'byoc': self.id})
        elif not domain:
            debug(self, 'BYOC trunk {}\'s SIP domain {} has no matching '
                  'connect.twilio.domain record; from_domain_sid will stay unset on '
                  'this trunk until the domain is synced.'.format(
                      self.friendly_name, twilio_domain.domain_name),
                  level='warning')

    @api.model
    def sync(self):
        client = self.env["connect.settings"].get_client()
        trunks = client.voice.v1.byoc_trunks.list()
        for trunk in trunks:
            rec = self.search([("sid", "=", trunk.sid)])
            if not rec:
                # Create trunk in Odoo:
                rec = self.with_context(skip_twilio_sync=True).create(
                    {
                        "sid": trunk.sid,
                        "friendly_name": trunk.friendly_name,
                        "connection_policy_sid": trunk.connection_policy_sid,
                        "cnam_lookup_enabled": bool(
                            getattr(trunk, 'cnam_lookup_enabled', False)),
                    }
                )
                rec._import_policy_targets(client)
                rec._import_byoc_domain(client, trunk)
                # Update voice URLs.
                rec.update_twilio_byoc(client)
                self.env["connect.settings"].connect_notify(
                    title="Twilio Sync",
                    message="BYOC trunk {} added".format(trunk.friendly_name),
                )
            else:
                # Trunk already in Odoo, update.
                rec.with_context(skip_twilio_sync=True).write(
                    {
                        "sid": trunk.sid,
                        "friendly_name": trunk.friendly_name,
                        "connection_policy_sid": trunk.connection_policy_sid,
                        "cnam_lookup_enabled": bool(
                            getattr(trunk, 'cnam_lookup_enabled', False)),
                    }
                )
                rec._import_policy_targets(client)
                rec._import_byoc_domain(client, trunk)
                rec.update_twilio_byoc(client)
        # Remove trunks that exist only in Odoo (trunk was removed in Twilio).
        # Skip entirely when the provider returned no trunks: far more likely
        # a mid-migration state or a compat provider without the Voice v1
        # surface than every trunk having been deleted — the alternative
        # unlinks every trunk (cascading its origination URIs) on one SYNC
        # click (same guard as connect.twilio.number).
        if not trunks:
            return
        trunks_to_remove = self.search([
            ("sid", "not in", [k.sid for k in trunks]),
            # Match by name too, so an account swap re-adopts trunks instead
            # of deleting every row whose SID no longer resolves.
            ("friendly_name", "not in", [k.friendly_name for k in trunks]),
        ])
        if trunks_to_remove:
            user_message = "BYOC(s) {} removed in Twilio!".format(
                ",".join([k.friendly_name for k in trunks_to_remove])
            )
            trunks_to_remove.with_context(skip_twilio_sync=True).unlink()
            self.env["connect.settings"].connect_notify(
                title="Twilio Sync", warning=True, sticky=True, message=user_message
            )

    def update_twilio_byoc(self, client=None):
        self.ensure_one()
        if not client:
            client = self.env["connect.settings"].get_client()
        try:
            trunk = client.voice.v1.byoc_trunks(self.sid)
            trunk.update(
                friendly_name=self.friendly_name,
                connection_policy_sid=self.connection_policy_sid or None,
                from_domain_sid=self.domain.sid or None,
                voice_url=self.voice_url,
                voice_fallback_url=self.voice_fallback_url,
                status_callback_url=self.voice_status_url,
                cnam_lookup_enabled=self.cnam_lookup_enabled,
            )
            debug(self, "BYOC {} updated.".format(self.friendly_name))
        except Exception as e:
            logger.exception("BYOC Update Exception:")
            raise ValidationError(format_connect_response(str(e)))
