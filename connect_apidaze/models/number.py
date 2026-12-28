from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from ..tools import wire
from ..tools.client import Client, ProviderError, call_uuid, number
from ..tools.policy import (
    CALL_KEY, inbound_number, listed_numbers, matches, script_ending, stored_route, xml)
from ..tools.route import Stage

SYNC_ONLY = 'Numbers come from the carrier. Use Read numbers from the carrier on the application.'
NOT_ON_A_COPY = 'This database is a copy, so it does not ask the phone service about numbers.'
NO_ANSWER = 'Connect could not read the numbers from the phone service, so nothing was changed. Try again later.'
UNEXPECTED = ('The phone service answered in a form Connect does not recognize, so nothing was changed. '
              'Ask for it to be checked.')

# In a call's stored route, the step that is no step: the number has no callflow of its own.
ASSIGNED_PERSON = 0
# The step that takes a message.
VOICEMAIL = -1

# Only code in this process can hold this object, so no request can claim to be the sync.
_SYNC = object()
# The most SIP phones a stored route rings at once, as many as one group step.
STORED_SEATS = 8
# A copy of each number's stored route in this process, with its application's bearer hash, so a fetch
# can still be answered when the database cannot: (database, application id, number) -> (hash, route).
_STORED_ROUTES = {}


class Number(models.Model):
    _name = 'connect.apidaze.number'
    _description = 'A phone number the carrier lists on one APIdaze application'
    _rec_name = 'e164'
    _order = 'e164'

    config_id = fields.Many2one(
        'connect.apidaze.config', string='Application', required=True, readonly=True, index=True,
        ondelete='restrict', help='The application the carrier lists this number on.')
    company_id = fields.Many2one(
        related='config_id.company_id', store=True, index=True,
        help='The company of the application. Only this company sees the number.')
    e164 = fields.Char(
        string='Number', required=True, readonly=True,
        help='The number in international form, as read from the carrier.')
    label = fields.Char(
        help='A name for this number, for your own use. Reading from the carrier leaves it alone.')
    user_ids = fields.Many2many(
        'res.users', 'connect_apidaze_number_user_rel', 'number_id', 'user_id', string='Assigned people',
        help='The people who may call from this number on this application. With no callflow, an '
             'incoming call rings one of them: the earliest account here with one approved SIP phone on '
             'this application.')
    callflow_id = fields.Many2one(
        'connect.apidaze.callflow', string='Call Flow', index=True, ondelete='restrict',
        help='What an incoming call to this number does, step by step, in place of ringing one '
             'assigned person. It has to be on the same application as the number.')
    listed = fields.Boolean(
        string='Listed by the carrier', default=True, readonly=True,
        help='Whether the carrier listed this number the last time Connect read them. '
             'Nobody can call from a number that is not listed.')
    voicemail = fields.Boolean(
        string='Leave a message', default=False,
        help='With no callflow, an incoming call leaves a message instead of ringing one assigned '
             'person. A callflow decides for itself. The caller records a message, and the recording '
             'is kept with the call.')

    stored_route = fields.Json(
        readonly=True, copy=False,
        help='What a call to this number rings when Connect cannot answer the carrier: the SIP phones of its '
             'steps, its first forward and the limits, rewritten when a callflow, phone or number changes and '
             'on every call. A browser is never in it. Empty when the line is not ready.')

    _config_number_unique = models.Constraint(
        'UNIQUE(config_id, e164)', 'This number is already on this application.')

    @api.constrains('e164')
    def _check_e164(self):
        for rec in self:
            try:
                number(rec.e164)
            except ProviderError:
                raise ValidationError('A number must be in international form, such as +13125550123.') from None

    @api.constrains('user_ids', 'config_id')
    def _check_people(self):
        for rec in self.sudo():
            if any(rec.company_id not in user.company_ids for user in rec.user_ids):
                raise ValidationError('A number can be assigned only to people in its company.')

    @api.constrains('callflow_id', 'config_id')
    def _check_callflow(self):
        for rec in self.sudo():
            if rec.callflow_id and rec.callflow_id.config_id != rec.config_id:
                raise ValidationError('A number can use only a callflow on its own application.')

    def _ringable_phone(self, user):
        """The one approved SIP phone or browser seat an incoming call to this number may ring for USER, or None."""
        self.ensure_one()
        return self.sudo().config_id._ringable_phone(user)

    def _rings_now(self, seat):
        """Whether SEAT rings a call: every approved seat does."""
        return bool(seat.approved)

    def _inbound_target(self):
        """Who an incoming call to a number with no callflow rings: (user, approved seat), or None.

        Only this map decides, and every part of a person's authority is read again here.
        """
        self.ensure_one()
        row = self.sudo()
        if not row.listed:
            return None
        for user in row.user_ids.sorted('id'):
            endpoint = row._ringable_phone(user)
            if endpoint and row._rings_now(endpoint):
                return user, endpoint
        return None

    def _seat_stage(self, pairs, ring=0):
        """One step that rings these (person, seat) pairs. SIP phones are dialed when there are any.

        A browser seat that is not approved is left out, so the step passes by and no caller is hung up on.
        A step with both kinds rings only its SIP phones, and so rings, notifies and records only
        their people. A step with browser seats alone parks the caller for them. Either way the people
        and the endpoint are those of the path the step takes, and no other.
        """
        pairs = [(user, seat) for user, seat in pairs if self._rings_now(seat)]
        phones = [(user, seat) for user, seat in pairs if seat.endpoint_type != 'browser']
        taken = phones or pairs
        if not taken:
            return Stage(ring=ring)
        people, first = taken[0][0].browse(), taken[0][1]
        for user, _seat in taken:
            people |= user
        if phones:
            identities = tuple(dict.fromkeys(seat.identity for _user, seat in phones))
            return Stage(identities, people, first, ring)
        return Stage((), people, first, ring, browsers=tuple(seat.id for _user, seat in taken))

    def _inbound_route(self):
        """The steps a new call to this number will walk, kept on its row when it rings."""
        self.ensure_one()
        row = self.sudo()
        if row.callflow_id:
            return row.callflow_id.step_ids.ids or [ASSIGNED_PERSON]
        if row.voicemail:
            return [VOICEMAIL]
        return [ASSIGNED_PERSON]

    def _inbound_stages(self, route):
        """Each step of ROUTE as it can ring now. Nothing is remembered about who could before."""
        self.ensure_one()
        row = self.sudo()
        if not row.listed:
            return [Stage() for _key in route]
        steps = row.env['connect.apidaze.callflow.step']
        stages = []
        for key in route:
            if key == ASSIGNED_PERSON:
                target = row._inbound_target()
                stages.append(row._seat_stage([target]) if target else Stage())
            elif key == VOICEMAIL:
                stages.append(Stage(voicemail=True))
            else:
                step = steps.browse(key).exists()
                stages.append(step._stage(row) if step else Stage())
        return stages

    def _route_snapshot(self):
        """The stored route this number's steps make now: {seats, forward, ring, talk, scope, own}.

        {} when the line is not ready, which a fault answers with a hangup. With no SIP phone and no forward,
        a fault takes a message. While calling is turned off only the first step that can ring is in it, since
        a later step waits on calling being turned on (`Inbound._ring`).
        """
        self.ensure_one()
        row = self.sudo()
        config = row.config_id
        if not config._line_ready():
            return {}
        dialing = config._dialing_on()
        seats, forward = [], ''
        for stage in row._inbound_stages(row._inbound_route()):
            if stage.forward:
                forward = forward or stage.forward
            elif stage.phones and not stage.browsers:
                seats.extend(stage.phones)
            if not dialing and (stage.phones or stage.browsers or stage.voicemail):
                break
        return {'seats': list(dict.fromkeys(seats))[:STORED_SEATS], 'forward': forward,
                'ring': config.ring_limit, 'talk': config._talk_seconds(), 'scope': config.destination_scope,
                'own': sorted(own for own in config._line_numbers() if own)}

    def _store_route(self):
        """Rewrite each number's stored route, and this process's copy of it, when it has changed."""
        for row in self.sudo():
            route = row._route_snapshot()
            if route != (row.stored_route or {}):
                super(Number, row).write({'stored_route': route})
            row._remember_route(route)

    def _remember_route(self, route):
        """Keep ROUTE as this process's copy of the number's route, with the bearer hash. (hash, route)."""
        self.ensure_one()
        row = self.sudo()
        found = (row.config_id.callback_hash, route or {})
        _STORED_ROUTES[(row.env.cr.dbname, row.config_id.id, row.e164)] = found
        return found

    @api.model
    def _stored_script(self, config_id, bearer, params):
        """The script for a fetch Connect could not answer: the called number's stored route, or a hangup.

        Only an incoming call's fetch carrying the application's bearer gets one. The database is asked in a
        cursor of its own, so a fault in the request's own cursor does not stop it: first for the route the
        number's steps make now, then, when that fails too, for its stored route. Only when the database
        cannot answer is this process's copy used, which may hold an older route and bearer hash. The call is
        then marked as the stored route's (`Inbound._stored_call`), which also decides whether its forward
        rings; when that cannot be written, the route answers without its forward.
        """
        called = inbound_number(params.get('destination_number'))
        if wire.JOIN in params or not called:
            return xml()
        try:
            sid = call_uuid(params.get(CALL_KEY))
        except ProviderError:
            return xml()

        def lookup(env, now):
            row = env[self._name].sudo().search([('config_id', '=', config_id), ('e164', '=', called)], limit=1)
            return row._remember_route(row._route_snapshot() if now else row.stored_route) if row else None
        found = _STORED_ROUTES.get((self.env.cr.dbname, config_id, called))
        for now in (True, False):
            try:
                found = self.env['connect.apidaze.intent']._transaction(lambda env: lookup(env, now))
                break
            except Exception:
                continue
        if not found or not found[1] or not matches(bearer, found[0]):
            return xml()
        ending = script_ending(params)
        try:
            return self.env['connect.apidaze.intent']._transaction(
                lambda env: env['connect.apidaze.inbound']._stored_call(config_id, called, sid, ending, found[1]))
        except Exception:
            return stored_route(called, found[1], ending, False)

    def _synced(self):
        return self.env.context.get('connect_apidaze_number_sync') is _SYNC

    @api.model_create_multi
    def create(self, vals_list):
        if not self._synced():
            raise ValidationError(SYNC_ONLY)
        rows = super().create(vals_list)
        rows._store_route()
        return rows

    def write(self, values):
        if {'config_id', 'e164', 'listed'} & values.keys() and not self._synced():
            raise ValidationError(SYNC_ONLY)
        if 'stored_route' in values:
            raise ValidationError('The stored route is written by Connect, not typed.')
        result = super().write(values)
        if {'listed', 'user_ids', 'callflow_id', 'voicemail'} & values.keys():
            self._store_route()
        return result

    @api.model
    def _sync_from_carrier(self, config):
        """Read what the carrier lists and record it. Only ever a GET.

        The caller has authorized the person. Nothing is locked while the carrier answers.
        """
        config.ensure_one()
        if self.env['ir.config_parameter'].sudo().get_param('database.is_neutralized'):
            raise UserError(NOT_ON_A_COPY)
        credentials = config._credentials()
        try:
            raw = Client(*credentials).numbers()
        except ProviderError:
            raise UserError(NO_ANSWER) from None
        try:
            listed = listed_numbers(raw)
        except ProviderError:
            raise UserError(UNEXPECTED) from None
        if not listed:
            return self._told('The phone service listed no numbers on this application, so nothing was changed.', 'warning')
        added, gone = self._apply_listed(config, listed)
        words = 'The phone service lists %d on this application. %d new, %d no longer listed.' % (
            len(listed), added, gone)
        return self._told(words, 'warning' if gone else 'success')

    @api.model
    def _apply_listed(self, config, listed):
        rows = self.sudo().with_context(connect_apidaze_number_sync=_SYNC)
        known = rows.search([('config_id', '=', config.id)])
        new = sorted(set(listed) - set(known.mapped('e164')))
        rows.create([{'config_id': config.id, 'e164': e164} for e164 in new])
        known.filtered(lambda row: row.e164 in listed and not row.listed).write({'listed': True})
        gone = known.filtered(lambda row: row.e164 not in listed and row.listed)
        gone.write({'listed': False})
        return len(new), len(gone)

    @api.model
    def _told(self, message, kind):
        return {'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'title': 'Numbers', 'message': message, 'type': kind, 'sticky': kind == 'warning'}}


# What else a stored route is read from: who may take a call (their account and groups), their Connect user and
# voice rows, and the line itself. A change to any of them rewrites the routes it can reach.
USER_ROUTE_FIELDS = frozenset({'group_ids', 'share', 'active', 'company_ids', 'company_id'})
GROUP_ROUTE_FIELDS = frozenset({'user_ids', 'implied_ids'})
TOOL_ROUTE_FIELDS = frozenset({'active', 'adapter', 'company_id'})


def _store_routes_of(users):
    """Rewrite the stored route of every number on an application where one of USERS has a seat.

    Nobody without a seat on an application can be in one of its routes, so no other number can change.
    """
    if users:
        users.env['connect.apidaze.endpoint'].sudo().with_context(active_test=False).search(
            [('user_id', 'in', users.ids)])._store_routes()


class Users(models.Model):
    _inherit = 'res.users'

    def write(self, values):
        result = super().write(values)
        if USER_ROUTE_FIELDS & values.keys():
            _store_routes_of(self)
        return result


class Groups(models.Model):
    _inherit = 'res.groups'

    def write(self, values):
        if not GROUP_ROUTE_FIELDS & values.keys():
            return super().write(values)
        before = self.sudo().all_user_ids
        result = super().write(values)
        _store_routes_of(before | self.sudo().all_user_ids)
        return result


class ConnectUserRoutes(models.Model):
    _inherit = 'connect.user'

    def write(self, values):
        before = self.sudo().user
        result = super().write(values)
        if 'user' in values:
            _store_routes_of(before | self.sudo().user)
        return result

    def unlink(self):
        users = self.sudo().user
        result = super().unlink()
        _store_routes_of(users)
        return result


class UserToolRoutes(models.Model):
    _inherit = 'connect.user.tool'

    @api.model_create_multi
    def create(self, vals_list):
        rows = super().create(vals_list)
        _store_routes_of(rows.sudo().user_id.user)
        return rows

    def write(self, values):
        users = self.sudo().user_id.user
        result = super().write(values)
        _store_routes_of(users | self.sudo().user_id.user)
        return result

    def unlink(self):
        users = self.sudo().user_id.user
        result = super().unlink()
        _store_routes_of(users)
        return result


class ToolRoutes(models.Model):
    _inherit = 'connect.tool'

    def write(self, values):
        result = super().write(values)
        if TOOL_ROUTE_FIELDS & values.keys():
            self.env['connect.apidaze.number'].sudo().with_context(active_test=False).search(
                [('config_id.tool_id', 'in', self.ids)])._store_route()
        return result
