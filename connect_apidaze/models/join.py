"""The one-time pass that lets a person's browser into the conference a caller waits in.

The carrier's browser client signs in with the application's key alone, and the key is given to
every approved browser seat. Anyone holding it can make the carrier fetch
the script address, with the right bearer and any parameters they like. So the bearer proves nothing on
a fetch that came from a browser. What a join takes is a pass: made when a ringing person presses Accept,
kept here only as its SHA-256, good for a few seconds, and spent by the first fetch that presents it. A
fetch that carries the pass's name and fails any check gets the hangup script, writes no row and goes no
further. The pass does not bound a fetch that omits it: that one is an ordinary fetch.

The pass is not counted against the inbound GET budget. A fetch here asks the carrier nothing, so
a flood of them costs the database one lookup each and cannot make a real incoming call refuse.
"""
from datetime import timedelta
import logging
import secrets

from odoo import api, fields, models

from ..tools import wire
from ..tools.client import ProviderError, call_uuid
from ..tools.policy import CALL_KEY, JOIN_SECONDS, conference, digest, matches, token, xml

_logger = logging.getLogger(__name__)


class Join(models.Model):
    _name = 'connect.apidaze.join'
    _description = 'A one-time pass for a browser to join the conference an incoming call waits in'
    _order = 'id desc'
    _rec_name = 'user_id'

    inbound_id = fields.Many2one(
        'connect.apidaze.inbound', string='Incoming call', required=True, readonly=True, index=True,
        ondelete='cascade', help='The incoming call this pass lets a browser into.')
    config_id = fields.Many2one(
        'connect.apidaze.config', string='Application', required=True, readonly=True, ondelete='cascade',
        help='The application the pass works on. A fetch for any other application is refused.')
    user_id = fields.Many2one(
        'res.users', string='Person', required=True, readonly=True, ondelete='cascade',
        help='The person who pressed Accept, and the only one the pass lets in.')
    token_hash = fields.Char(
        required=True, readonly=True, copy=False,
        help='The SHA-256 of the pass. The pass itself is given to the browser once and kept nowhere.')
    expires = fields.Datetime(
        required=True, readonly=True,
        help='When the pass stops working, whether or not anyone used it.')
    consumed_at = fields.Datetime(
        readonly=True, help='When a fetch spent the pass. It works once.')
    leg_sid = fields.Char(
        string='Browser call UUID', readonly=True, copy=False,
        help='The call UUID the browser leg named when it spent the pass. Connect only reads it, to notice '
             'that the person left, and never asks the carrier to end it.')
    leg_seen = fields.Boolean(
        string='Browser leg found', readonly=True, default=False,
        help='Whether a read of the browser leg\'s call UUID found it at the carrier. Only a leg that was found '
             'and is then gone is taken for a person who left.')

    _token_unique = models.Constraint('UNIQUE(token_hash)', 'A pass is made once.')

    @api.model
    def _mint(self, inbound, user):
        """A new pass for USER to join INBOUND, returned in the clear once. Their unspent ones are gone.

        The caller has checked that USER may answer now.
        """
        plain = secrets.token_urlsafe(32)
        rows = self.sudo()
        rows.search([('inbound_id', '=', inbound.id), ('user_id', '=', user.id), ('consumed_at', '=', False)]).unlink()
        rows.create({
            'inbound_id': inbound.id, 'config_id': inbound.config_id.id, 'user_id': user.id,
            'token_hash': digest(plain), 'expires': fields.Datetime.now() + timedelta(seconds=JOIN_SECONDS)})
        return plain

    @api.model
    def _fetch(self, config_id, bearer, params):
        """The script for a fetch that carries a pass: the caller's conference, or the hangup script.

        Every failure answers with the hangup script. Authority is read again after the pass is spent,
        since the call, the seat and the person may all have changed while the browser set up its audio.
        """
        given = params.get(wire.JOIN)
        if not token(bearer) or not token(given):
            return xml()
        try:
            leg = call_uuid(params.get(CALL_KEY))
        except ProviderError:
            leg = False
        transaction = self.env['connect.apidaze.intent']._transaction

        def spend(env):
            config = env['connect.apidaze.config'].sudo().browse(config_id).exists()
            if not (config and matches(bearer, config.callback_hash)):
                return None
            now = fields.Datetime.now()
            joins = env[self._name].sudo()
            named = joins.search([('token_hash', '=', digest(given)), ('config_id', '=', config.id)], limit=1)
            if not named:
                return None
            # The call's row is locked before the pass is spent, the order a new pass takes them in.
            env['connect.apidaze.inbound']._row(named.inbound_id.id)
            env.cr.execute("""
                UPDATE connect_apidaze_join SET consumed_at = %(now)s
                 WHERE token_hash = %(hash)s AND config_id = %(config)s
                   AND consumed_at IS NULL AND expires > %(now)s
             RETURNING id""", {'now': now, 'hash': digest(given), 'config': config.id})
            found = env.cr.fetchone()
            if not found:
                return None
            joins.invalidate_model()
            row = joins.browse(found[0])
            row.write({'leg_sid': leg or False})
            room = row.inbound_id._joined(row, now)
            return (row.inbound_id.id, room) if room else None
        spent = transaction(spend)
        if not spent:
            return xml()
        inbound_id, room = spent
        self.env['connect.apidaze.inbound']._emit_row(inbound_id)
        return conference(room)
