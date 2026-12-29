import ipaddress
import logging
import re
import time

from psycopg2.errors import LockNotAvailable

from odoo import _, fields, models, api
from odoo.exceptions import UserError, ValidationError
from odoo.models import Constraint
from odoo.tools import hmac

logger = logging.getLogger(__name__)

LOAD_LOCK = (3, 'connect.freeswitch.gateway')
# How long a removed gateway may take to sign out of its carrier.
REMOVAL_CHECKS = 20
REMOVAL_PAUSE = 0.5
# Seconds the switch may stay silent. Others who save a gateway wait meanwhile.
ANSWER_LIMIT = 20


class SwitchRefused(Exception):
    """The switch did not do what it was asked. The message says why, as a sentence about the switch."""


class LoadedGateway(models.Model):
    _name = 'connect.freeswitch.gateway.loaded'
    _description = 'SIP Gateway on the Switch'

    name = fields.Char(required=True, readonly=True, help='Name of a gateway the switch was given.')
    digest = fields.Char(
        readonly=True,
        help='Fingerprint of the configuration it was given. Empty while it is not known what the switch holds.')

    _name_uniq = Constraint('UNIQUE(name)', 'The switch holds one gateway of each name.')


class FreeSwitchGateway(models.Model):
    _name = 'connect.freeswitch.gateway'
    _description = 'SIP Gateway'
    _order = 'name'

    name = fields.Char(required=True, help='Name FreeSWITCH knows the gateway by.')
    proxy = fields.Char(required=True, help='SIP proxy address (e.g. sip.provider.com)')
    username = fields.Char(help='User name the gateway signs in to the carrier with.')
    # Upstream SIP trunk secret. Admin-only at the field level so the
    # Connect User group and the public-webhook identity (both have model
    # read on gateways) cannot pull it over RPC — a toll-fraud vector.
    # The sofia config render reads it via sudo() (freeswitch_xml.py).
    password = fields.Char(groups="connect.group_admin",
        help='Password the gateway signs in to the carrier with.')
    register = fields.Boolean(default=True, help='Register with the carrier so it sends incoming calls here.')
    realm = fields.Char(help='Carrier address the gateway registers with.')
    from_domain = fields.Char(help='Domain shown in the From header of outgoing calls.')
    caller_id_in_from = fields.Boolean(help='Use caller ID in From header')
    expire_seconds = fields.Integer(default=3600, help='Seconds a registration lasts before it is renewed.')
    retry_seconds = fields.Integer(default=30, help='Seconds to wait before retrying a failed registration.')
    inbound_ips = fields.Text(
        string='Inbound IPs',
        help='IP addresses or CIDR ranges (one per line) allowed to send '
             'inbound calls without SIP authentication. '
             'Example: 185.3.68.0/24')
    active = fields.Boolean(default=True, help='Clear to stop using the gateway.')

    _name_uniq = Constraint('UNIQUE(name)', 'Gateway name must be unique!')

    @api.constrains('name')
    def _check_name(self):
        for record in self:
            if record.name and not re.match(r'^[a-zA-Z0-9_.-]+$', record.name):
                raise ValidationError(
                    _("Gateway name '%s' contains invalid characters. Only letters, digits, hyphens, underscores and dots are allowed.", record.name))

    @api.constrains('inbound_ips')
    def _check_inbound_ips(self):
        for record in self:
            for line in (record.inbound_ips or '').splitlines():
                ip = line.strip()
                if not ip:
                    continue
                try:
                    ipaddress.ip_network(ip, strict=False)
                except ValueError:
                    raise ValidationError(
                        _("Invalid IP address or CIDR range: '%s'", ip))

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        self._schedule_switch_load()
        if any(v.get('inbound_ips') for v in vals_list):
            self._reload_acl()
        return records

    def write(self, vals):
        result = super().write(vals)
        self._schedule_switch_load()
        if 'inbound_ips' in vals or 'active' in vals:
            self._reload_acl()
        return result

    def unlink(self):
        has_ips = any(r.inbound_ips for r in self)
        result = super().unlink()
        self._schedule_switch_load()
        if has_ips:
            self._reload_acl()
        return result

    def action_load_again(self):
        """Send these gateways to the switch as they are saved, whatever it was last given."""
        self.check_access('write')
        if not self.env['connect.settings'].sudo().get_param('freeswitch_xmlrpc_host'):
            raise UserError(_('Set the FreeSWITCH host in the settings first.'))
        self._schedule_switch_load(again=self.mapped('name'))
        self._reload_acl()

    def _schedule_switch_load(self, again=()):
        """Load the gateways on the switch once this transaction commits.

        The switch fetches its configuration in a request of its own, which
        reads only committed rows. Those named in ``again`` are sent even when
        nothing about them changed.
        """
        callbacks = self.env.cr.postcommit
        if 'connect_freeswitch_gateway_load' not in callbacks.data:
            callbacks.data['connect_freeswitch_gateway_load'] = set()
            callbacks.add(self.browse()._load_on_switch)
        callbacks.data['connect_freeswitch_gateway_load'].update(again)

    def _load_on_switch(self):
        """Bring the switch up to the committed gateways, and tell the person who saved when it fails.

        The rows are saved by now, so a failure is a notice and never undoes the save.
        """
        again = self.env.cr.postcommit.data.pop('connect_freeswitch_gateway_load', set())
        with self.env.registry.cursor() as cr:
            env = self.env(cr=cr, su=True)
            try:
                failure = env[self._name]._load_in_turn(again)
            except Exception:
                cr.rollback()
                logger.exception('Gateways were not loaded on the switch')
                failure = _('an unexpected error, which the server log names.')
            if failure:
                logger.error('Gateways were not loaded on the switch: %s', failure)
                self._tell_saver(env, _(
                    'The gateway is saved, but the phone switch may not have it, so its line may be down: %s '
                    'Open a gateway and press Load again.', failure))
            elif again:
                self._tell_saver(env, _('The phone switch has loaded %s again.', ', '.join(sorted(again))),
                                 warning=False)

    def _tell_saver(self, env, message, warning=True):
        env['connect.settings'].connect_notify(
            message, title=_('Phone switch'), notify_uid=self.env.uid, sticky=warning, warning=warning)

    @api.model
    def _load_in_turn(self, again=()):
        """Load the changes while no other worker does. Returns why it failed, or nothing.

        A change saved while another is being loaded waits here and then loads
        whatever still differs, so the settings saved last reach the switch. The
        lock belongs to the session: the commit after it gives the comparison a
        snapshot taken once the wait is over.
        """
        cr = self.env.cr
        cr.execute("SET LOCAL lock_timeout = '60s'")
        try:
            cr.execute("SELECT pg_advisory_lock(%s, hashtext(%s))", LOAD_LOCK)
        except LockNotAvailable:
            cr.rollback()
            return _('an earlier change is still being loaded.')
        try:
            cr.commit()
            self.env.invalidate_all()
            failure = None
            try:
                self._load_changes(again)
            except SwitchRefused as error:
                failure = str(error)
            # What did reach the switch is kept, also after a refusal.
            cr.commit()
            return failure
        except BaseException:
            cr.rollback()
            raise
        finally:
            cr.execute("SELECT pg_advisory_unlock(%s, hashtext(%s))", LOAD_LOCK)

    @api.model
    def _load_changes(self, again=()):
        """Send the switch only the gateways that differ from what it was last given.

        A rescan adds the gateways the switch does not have and leaves the rest,
        the phones and the calls alone. It ignores a gateway it already has, so
        one that changed is removed first.

        What is sent is noted as unknown beforehand: a switch that falls silent
        may still have acted, and the next save then sends it again. So are
        those named in ``again``, which are sent whether or not they differ.
        """
        settings = self.env['connect.settings']
        if not settings.get_param('freeswitch_xmlrpc_host'):
            return
        wanted = self._switch_digests()
        held = {row.name: row for row in self.env['connect.freeswitch.gateway.loaded'].search([])}
        gone = [name for name in {*held, *again} if name not in wanted]
        changed = [name for name in wanted
                   if name in again or name not in held or held[name].digest != wanted[name]]
        if not gone and not changed:
            return
        Loaded = self.env['connect.freeswitch.gateway.loaded']
        for name in gone + changed:
            if name in held:
                held[name].digest = False
            else:
                held[name] = Loaded.create({'name': name})
        self.env.cr.commit()
        if 'Invalid Profile' in self._ask_switch('status profile external'):
            self._ask_switch('profile external start', 'started successfully')
            # Not the gateways as they are now: one saved since may have missed the start.
            self._note_loaded(wanted)
            return
        for name in gone + changed:
            # The switch says so when it has no such gateway, which is as good.
            self._ask_switch('profile external killgw %s' % name)
            if name in gone:
                held[name].unlink()
        if not changed:
            return
        self._wait_until_removed(set(gone + changed))
        self._ask_switch('profile external rescan', '+OK')
        missing = []
        for name in changed:
            if 'Invalid Gateway' in self._ask_switch('status gateway %s' % name):
                missing.append(name)
            else:
                held[name].digest = wanted[name]
        if missing:
            raise SwitchRefused(_('it did not take %s.', ', '.join(missing)))

    @api.model
    def _wait_until_removed(self, names):
        """Let the switch sign out of the carrier before it signs in again.

        The sign-out names the same contact as the new sign-in, so one that
        arrives later would end the new registration.
        """
        for _attempt in range(REMOVAL_CHECKS):
            listed = set()
            for state in ('up', 'down'):
                listed.update(self._ask_switch('profile external gwlist %s' % state).split())
            if not listed.intersection(names):
                return
            time.sleep(REMOVAL_PAUSE)
        logger.warning('The switch still lists removed gateways: %s', ', '.join(sorted(names)))

    @api.model
    def _ask_switch(self, args, expected=''):
        reply, error = self.env['connect.settings']._freeswitch_rpc('sofia', args, timeout=ANSWER_LIMIT)
        if error is not None:
            raise SwitchRefused(_('it did not answer (%s).', error.lower()))
        reply = reply or ''
        if expected not in reply:
            raise SwitchRefused(_('it answered "%s".', ' '.join(reply.split())[:200]))
        return reply

    @api.model
    def _switch_digests(self):
        """``{name: fingerprint of the configuration the switch is given}`` of the gateways in use."""
        return {
            gateway.name: hmac(self.env(su=True), 'connect_freeswitch_gateway',
                               str(gateway.sudo().generate_sofia_gateway_xml()))
            for gateway in self.search([('active', '=', True)])}

    @api.model
    def _note_loaded(self, digests=None):
        """Record that the switch holds the gateways with these fingerprints, by default all in use as they are now."""
        Loaded = self.env['connect.freeswitch.gateway.loaded'].sudo()
        Loaded.search([]).unlink()
        Loaded.create([{'name': name, 'digest': digest}
                       for name, digest in (self._switch_digests() if digests is None else digests).items()])

    def _reload_acl(self):
        """Schedule a FreeSWITCH ACL reload after the commit, so the gateway
        IPs are visible to the separate xml_curl request."""
        self.env.cr.postcommit.add(
            self.env['connect.freeswitch.gateway']._apply_acl_reload)

    @api.model
    def _apply_acl_reload(self):
        """Ask FreeSWITCH to reload ACL configuration."""
        with self.env.registry.cursor() as cr:
            env = self.env(cr=cr, su=True)
            _reply, error = env['connect.settings']._freeswitch_rpc('reloadacl', timeout=ANSWER_LIMIT)
            if error not in (None, 'NOT CONFIGURED'):
                self._tell_saver(env, _(
                    'The gateway is saved, but the phone switch still uses the earlier list of inbound IPs: '
                    'it did not answer (%s). Open the gateway and press Load again.', error.lower()))

    @api.model
    def _get_all_acl_ips(self):
        """Return list of ACL entries from all active gateways with inbound IPs."""
        gateways = self.search([('active', '=', True), ('inbound_ips', '!=', False)])
        result = []
        for gw in gateways:
            for line in (gw.inbound_ips or '').splitlines():
                ip = line.strip()
                if ip:
                    # FreeSWITCH ignores an address without a mask.
                    network = ipaddress.ip_network(ip, strict=False)
                    result.append({'ip': str(network), 'gateway': gw.name})
        return result

    def generate_sofia_gateway_xml(self):
        """Generate FreeSWITCH gateway XML string."""
        self.ensure_one()
        return self.env['connect.freeswitch.template'].render('config_sofia_gateway', {
            'name': self.name,
            'proxy': self.proxy,
            'username': self.username or '',
            'password': self.password or '',
            'register': 'true' if self.register else 'false',
            'realm': self.realm or '',
            'from_domain': self.from_domain or '',
            'caller_id_in_from': self.caller_id_in_from,
            'expire_seconds': str(self.expire_seconds),
            'retry_seconds': str(self.retry_seconds),
        })
