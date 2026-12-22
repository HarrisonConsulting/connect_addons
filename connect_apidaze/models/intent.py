from datetime import timedelta
import logging
import secrets
import time

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from ..tools import dial_policy
from ..tools.client import SCRIPT_GET_BUDGET, ProviderError, call_uuid
from ..tools import wire, words
from ..tools.policy import (
    CALL_KEY, DEADLINE_GRACE, NO_CALL_GRACE, SCRIPT_PENDING, STAGE_FETCHES, WATCHDOG_GRACE,
    child_ids, digest, inbound_number, leg_seen, matches, nonce_seen, script_ending,
    token, verified_call, xml)

_logger = logging.getLogger(__name__)

# How many calls one cron run looks at, and how long it may keep working, in seconds.
CRON_BATCH = 50
CRON_SECONDS = 50
# How soon after a dial instruction Connect first looks at the call.
FIRST_LOOK_SECONDS = 10
# What a fetch asks of a held incoming call: to ring its first step, once a GET confirms it.
HELD = 'held'
# What a fetch of a call the number's stored route took is answered with: that route, as for a fault.
STORED = 'stored'
# How a GET of an incoming call failed: the carrier has no such call, or its script has not reached the call yet. Any
# other failure is no answer.
ABSENT = 'absent'
NOT_YET = 'not_yet'
UNANSWERED = 'unanswered'

NOT_LIVE = 'That call has ended or has not connected yet, so nothing was changed.'



def _children(client, sid):
    """Verified child UUIDs; an absent children list of an absent call is empty."""
    try:
        return child_ids(client.children(sid), sid)
    except ProviderError as exc:
        if exc.code != 'absent':
            raise
        try:
            client.call(sid)
        except ProviderError as parent:
            if parent.code == 'absent':
                return []
        raise exc


def _get_failure(exc):
    """What a failed GET of an incoming call says: ABSENT, NOT_YET, or UNANSWERED."""
    if isinstance(exc, ProviderError) and exc.code == 'absent':
        return ABSENT
    if isinstance(exc, ProviderError) and exc.status == SCRIPT_PENDING:
        return NOT_YET
    return UNANSWERED


def _still_there(client, sid, known):
    """Every leg this call is known to have, and whether the carrier has any of them.

    Only a GET that answers absent counts as gone. Anything else is not an ending.
    """
    legs = sorted(set(known) | set(_children(client, sid)))
    for leg in [sid] + legs:
        try:
            client.call(leg)
            return legs, True
        except ProviderError as exc:
            if exc.code != 'absent':
                return legs, True
    return legs, False


class Intent(models.Model):
    _name = 'connect.apidaze.intent'
    _inherit = ['connect.apidaze.ledger.retry']
    _description = 'Durable non-retryable APIdaze originate intent'
    _order = 'id desc'

    key = fields.Char(required=True, index=True,
        help='Unique key that keeps the same call from being placed twice.')
    endpoint_id = fields.Many2one('connect.apidaze.endpoint', required=True, ondelete='restrict',
        help='Phone the call rang first.')
    company_id = fields.Many2one('res.company', required=True, ondelete='restrict',
        help='Company the call was placed for.')
    user_id = fields.Many2one('res.users', required=True, ondelete='restrict',
        help='Person who placed the call.')
    config_id = fields.Many2one('connect.apidaze.config', required=True, ondelete='restrict',
        help='Application the call was placed on.')
    tool_id = fields.Many2one('connect.tool', readonly=True, ondelete='restrict',
                              help='The line this call was placed on. Empty on calls placed before calls recorded it.')
    endpoint = fields.Char(string='Endpoint Identity', required=True,
                           help='Identity of the endpoint when the intent was created; the call is verified against it.')
    profile_binding = fields.Char(help='Retired. Kept untouched on older records and never read.')
    duration_limit = fields.Integer(required=True, default=60,
        help='How long this call may run, in seconds, as set when it was placed. A lower limit set since then still applies.')
    res_model = fields.Char(help='Model of the record the call was started from.')
    res_id = fields.Integer(help='Id of the record the call was started from.')
    cleanup_receipts = fields.Json(default=lambda self: {},
        help='What the phone service confirmed when the call was cleaned up.')
    ledger_done = fields.Boolean(default=False, help='Whether the call history holds this call.')
    ledger_waiting = fields.Boolean(
        default=False, readonly=True,
        help='Whether the call history has not taken this call yet, because a write failed. '
             'The hourly replay writes it.')
    caller = fields.Char(required=True, help='Number the call was placed from.')
    destination = fields.Char(required=True, help='Number the call was placed to.')
    nonce_hash = fields.Char(required=True, copy=False,
        help='SHA256 of the one-time value that shows a script fetch belongs to this call.')
    expires = fields.Datetime(required=True, help='When an unanswered call stops being connectable.')
    state = fields.Selection([(v, v) for v in (
        'unknown', 'accepted', 'dialing', 'cancel_pending', 'completed')],
        required=True, default='unknown',
        help='Where the call stands: unknown, accepted, dialing, being cancelled or completed.')
    sid = fields.Char(index=True, help='Identifier the phone service gave the call.')
    children = fields.Json(default=lambda self: [],
        help='Identifiers of the call legs the phone service confirmed.')
    consumed = fields.Boolean(default=False, help='Whether the one-time value has been used.')
    verification_attempts = fields.Integer(default=0,
        help='How many times the call was checked with the phone service.')
    stop = fields.Boolean(default=False, help='Set when the call must not be continued.')
    stage_fetches = fields.Json(default=lambda self: {},
        help='How many script fetches asked the carrier about this call at each stage of its life.')
    post_outcome = fields.Selection(
        [('acknowledged', 'The carrier acknowledged it'), ('unknown', 'Connect never got an answer')],
        string='Request to the carrier', readonly=True,
        help='What came back when Connect asked the carrier to place this call. '
             'An acknowledgment does not say the call exists.')
    deadline = fields.Datetime(readonly=True,
        help='When Connect stops waiting and asks the carrier to end this call: the answer window, '
             'the ring limit and the talk limit, added up when the call was placed. '
             'Empty on calls placed before this was recorded.')
    answered_at = fields.Datetime(string="Picked up (Connect's clock)", readonly=True,
        help="When Connect told the carrier to ring the other number, after your phone answered. "
             "This is Connect's clock, not the carrier's bill.")
    leg_seen = fields.Json(
        readonly=True, copy=False, groups='base.group_system',
        help='What the call read said about the phone that rang first: whether it named this call, '
             'carried its one-time value, and showed this phone. Words only, never a number or an address.')
    ended_at = fields.Datetime(string="Ended (Connect's clock)", readonly=True,
        help="When Connect first saw the call had ended, or closed it. It can be up to a few minutes "
             "after the call really ended, so a duration from it is Connect's clock, not the carrier's bill.")
    ending = fields.Selection([
        ('gone', 'The carrier no longer has the call'),
        ('never_named', 'No call was ever named in the answer window'),
        ('unconfirmed', 'Closed without an answer from the carrier'),
    ], string='How Connect knows it ended', readonly=True,
        help='Only the first says the carrier confirmed anything. Connect closes the others on its '
             'own, so that one call nobody can confirm does not stop a person from calling.')
    untrusted_ending = fields.Char(string='What the script fetch said (unchecked)', readonly=True,
        help='What a script fetch said about how the call ended. Anyone holding the script address '
             'could send it, so nothing relies on it.')
    in_call_told = fields.Boolean(default=False, readonly=True,
        help='Whether the person has been told this call is up and the call history has its row.')

    # Odoo 19 native SQL constraints.
    _key_unique = models.Constraint('UNIQUE(company_id, user_id, key)', 'Intent key already used.')
    _sid_unique = models.Constraint('UNIQUE(sid)', 'Call UUID already claimed.')

    @api.model
    def _transaction(self, operation):
        """An explicit committed side-effect journal, independent of RPC rollback.

        No caller context is copied (in particular no sudo/company overrides).
        Test subclasses may replace ONLY this boundary to avoid real commits.
        """
        with self.env.registry.cursor() as cr:
            cr.execute('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')
            env = api.Environment(cr, self.env.uid, {})
            result = operation(env)
            cr.commit()
            return result

    @api.model
    def _actor(self):
        user = self.env.user
        if not user.active or user._is_public() or user.share or not user.has_group('connect.group_user'):
            raise AccessError(_('An authenticated Connect user is required.'))
        if not user.connect_user:
            raise AccessError(_('An owned Connect user is required.'))
        return user

    @api.model
    def _owned(self, key, company_id):
        user = self._actor()
        if company_id not in user.company_ids.ids:
            raise AccessError(_('Company is not assigned to this user.'))
        rec = self.sudo().search([
            ('key', '=', key), ('user_id', '=', user.id), ('company_id', '=', company_id)], limit=1)
        if not rec:
            raise AccessError(_('Unknown call intent.'))
        rec._lock()
        return rec

    def _lock(self):
        self.ensure_one()
        self.env.cr.execute('SELECT id FROM connect_apidaze_intent WHERE id=%s FOR UPDATE', [self.id])
        self.invalidate_recordset()

    def _result(self):
        return {'intent_key': self.key, 'state': self.state, 'call_uuid': self.sid or False}

    @api.model
    def _originate(self, destination, key, company_id, res_model=None, res_id=None, tool_id=None, caller_id=None):
        if not token(key):
            raise ValidationError(_('Supply a stable random idempotency_key (43–128 URL-safe characters).'))
        self._actor()
        nonce = secrets.token_urlsafe(32)

        def claim(env):
            model = env[self._name]
            user = model._actor()
            if company_id not in user.company_ids.ids:
                raise AccessError(_('Company is not assigned to this user.'))
            if bool(res_model) != bool(res_id):
                raise ValidationError(_('Record model and ID must be supplied together.'))
            if res_model:
                record = env[res_model].browse(int(res_id)).exists()
                if not record:
                    raise AccessError(_('Origin record does not exist.'))
                record.check_access('read')
                if 'company_id' in record._fields and record.company_id and record.company_id.id != company_id:
                    raise AccessError(_('Origin record company mismatch.'))
            # Serialize all claims by owner: a new key cannot bypass an in-flight call.
            env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', [16826, user.id])
            old = model.sudo().search([
                ('key', '=', key), ('user_id', '=', user.id), ('company_id', '=', company_id)], limit=1)
            if old:
                if (old.destination != destination or (old.res_model or None) != (res_model or None)
                        or (old.res_id or None) != (res_id or None)
                        or (tool_id and old.config_id.tool_id.id != tool_id)
                        or (caller_id and old.caller != caller_id)):
                    raise ValidationError(_('Idempotency key is bound to another destination.'))
                return old.id, False
            if model.sudo().search_count([('user_id', '=', user.id), ('state', '!=', 'completed')]):
                raise ValidationError(_('You already have a call open. End it first. If it has already '
                                      'ended, Connect closes it soon after.'))
            if not tool_id:
                raise AccessError(_('You have no APIdaze line. An administrator assigns one on your Connect user.'))
            endpoints = env['connect.apidaze.endpoint'].sudo().search([
                ('user_id', '=', user.id), ('company_id', '=', company_id),
                ('config_id.tool_id', '=', tool_id), ('approved', '=', True),
                ('endpoint_type', '=', 'sipaccount')], limit=2)
            if not endpoints:
                raise AccessError(words.NO_SEAT)
            if len(endpoints) != 1:
                raise AccessError(words.MANY_SEATS)
            endpoint = endpoints[0]
            config = endpoint.config_id
            if config.tool_id.company_id.id != company_id or config.tool_id.adapter != 'apidaze':
                raise AccessError(_('APIdaze tool company mismatch.'))
            if not config._line_held_by(user):
                raise AccessError(_('This line is not assigned to you.'))
            caller = user.connect_user.sudo()._apidaze_caller_id(config, endpoint, caller_id)
            refusal = config._dial_refusal(destination, endpoint)
            if refusal:
                raise UserError(refusal)
            config._placing_client(endpoint, user)  # Custody and a callback, before claiming.
            # Serialize by application as well: without it, two people could each take its last call.
            env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', [16827, config.id])
            refusal = dial_policy.cap_refusal(
                model._calls_since(('user_id', '=', user.id), hours=1), config.calls_per_user_hour,
                config._calls_today(), config.calls_per_config_day)
            if refusal:
                raise UserError(refusal)
            now = fields.Datetime.now()
            expires = now + timedelta(seconds=config.answer_window)
            talk = config._talk_seconds()
            rec = model.sudo().create({
                'key': key, 'endpoint_id': endpoint.id, 'company_id': company_id,
                'user_id': user.id, 'config_id': config.id, 'tool_id': config.tool_id.id,
                'endpoint': endpoint.identity,
                'duration_limit': talk, 'res_model': res_model, 'res_id': res_id,
                'caller': caller, 'destination': destination,
                'nonce_hash': digest(nonce),
                'expires': expires,
                'deadline': expires + timedelta(seconds=config.ring_limit + talk + DEADLINE_GRACE),
            })
            return rec.id, True

        rec_id, fresh = self._transaction(claim)
        if fresh:
            self._transaction(lambda env: env[self._name]._row(rec_id)._publish_state('calling'))
            # The unknown intent is already committed before any POST. No code
            # path retries it, even after worker death, rollback or timeout.
            def prepare(env):
                rec = env[self._name].sudo().browse(rec_id)
                rec._lock()
                if (rec.stop or rec.state != 'unknown' or rec.expires <= fields.Datetime.now()
                        or rec.endpoint_id.identity != rec.endpoint
                        or not rec._destination_allowed()
                        or not rec._caller_allowed()):
                    rec._publish_state('failed')
                    return None
                try:
                    client = rec.config_id._placing_client(rec.endpoint_id, rec.user_id)
                except Exception:
                    rec._publish_state('failed')
                    return None  # Leave durable unknown; never log custody exceptions.
                return (client, (rec.endpoint, rec.caller, nonce, rec.config_id.region),
                        {'dial_timeout': rec.config_id.ring_limit})

            # The POST only acknowledges. Whatever it answers, the intent stays durable
            # unknown until a verified GET names the call; provider exceptions are not logged.
            def record(env, raw, outcome):
                rec = env[self._name]._row(rec_id)
                rec.post_outcome = outcome or 'acknowledged'
                if outcome and rec.state == 'unknown':
                    rec._publish_state('unknown')

            self._submit(prepare, record)
        return self._transaction(lambda env: env[self._name]._owned(key, company_id)._result())

    @api.model
    def _calls_since(self, who, hours):
        """Calls claimed within the last HOURS. Call inside the claim, holding its locks."""
        since = fields.Datetime.now() - timedelta(hours=hours)
        return self.sudo().search_count([who, ('create_date', '>=', since)])

    @api.model
    def _submit(self, prepare, record):
        """Run the single POST between two locked transactions, holding no row lock while it waits.

        The script fetch that answers leg 1 locks this same row, and the POST may not
        return until that answer. At-most-once rests on the claim's `fresh`, not on a lock.
        """
        request = self._transaction(prepare)
        if request is None:
            return
        client, args, kwargs = request
        try:
            raw, outcome = client.originate(*args, **kwargs), None
        except Exception:
            raw, outcome = None, 'unknown'
        self._transaction(lambda env: record(env, raw, outcome))

    @api.model
    def _row(self, rec_id):
        """One intent by id, locked. For code that already holds authority over it."""
        rec = self.sudo().browse(rec_id)
        rec._lock()
        return rec

    @api.model
    def _callback(self, config_id, bearer, params):
        """Answer one script fetch: a join pass, an ordinary call by nonce, or an incoming call.

        Authenticate, then ask the carrier, then decide.

        No row lock is held while the carrier answers, so the row stays free for a cancel
        and a slow carrier holds up nothing but this worker, for a bounded time. Any
        failure answers with the hangup script, which fails closed.
        """
        if not token(bearer) or not isinstance(params, dict):
            return xml()
        if wire.JOIN in params:
            return self.env['connect.apidaze.join']._fetch(config_id, bearer, params)
        nonce = params.get('destination_number')
        if not token(nonce):
            return self._inbound_candidate(config_id, bearer, params)
        try:
            sid = call_uuid(params.get(CALL_KEY))
        except ProviderError:
            return xml()
        ending = script_ending(params)

        def authentic_config(env):
            config = env['connect.apidaze.config'].sudo().browse(config_id).exists()
            return config if config and matches(bearer, config.callback_hash) else None

        def admit(env):
            config = authentic_config(env)
            if not config:
                return None
            rec = env[self._name].sudo().search([
                ('config_id', '=', config.id), ('nonce_hash', '=', digest(nonce))], limit=1)
            if not rec:
                return None
            rec._lock()
            client = rec._admit_fetch(sid, ending)
            return (rec.id, client) if client else None
        # Commits what this fetch cost, and any fence it raised, before anyone is asked.
        admitted = self._transaction(admit)
        if not admitted:
            return xml()
        rec_id, client = admitted
        try:
            raw = client.call(sid)
        except Exception:
            return xml()

        def answer(env):
            if not authentic_config(env):
                return xml()
            return env[self._name]._row(rec_id)._answer_fetch(sid, raw, ending)
        # Commit consumption BEFORE returning XML. Lost response fails closed.
        return self._transaction(answer)

    @api.model
    def _inbound_candidate(self, config_id, bearer, params):
        """A fetch that names a number and no call of Connect's: perhaps someone calling in.

        Nothing about it is believed until a GET under this application's own credentials
        agrees, and nobody is rung or dialed before that. A call's first fetch is parked or held,
        since the carrier cannot be asked about a call its script has not answered yet: the row is
        written as parked, and the look (browsers only) or the carrier's next fetch (any other step)
        confirms it. A GET that fails without saying the call is gone serves the number's stored route,
        except on a held call whose script the carrier says has not reached it yet, which is held again
        while its window lasts (`Inbound._ring_held`). A call the stored route took is answered by it
        from then on. A value shaped like a nonce that matched nothing is a stale outbound fetch, not this.
        """
        called = inbound_number(params.get('destination_number'))
        if not called:
            return xml()
        try:
            sid = call_uuid(params.get(CALL_KEY))
        except ProviderError:
            return xml()
        ending = script_ending(params)

        def authentic_config(env):
            config = env['connect.apidaze.config'].sudo().browse(config_id).exists()
            return config if config and matches(bearer, config.callback_hash) else None

        def admit(env):
            config = authentic_config(env)
            return env['connect.apidaze.inbound']._admit_fetch(config, called, sid, ending) if config else None
        # Commits what this fetch cost before anyone is asked, holding no lock while the carrier answers.
        admitted = self._transaction(admit)
        if not admitted:
            return xml()
        client, number_id, after = admitted
        stored = self.env['connect.apidaze.number']._stored_script
        if after == STORED:
            return stored(config_id, bearer, params)
        if after is None:
            def park(env):
                config = authentic_config(env)
                return env['connect.apidaze.inbound']._park(config, number_id, sid) if config else (xml(), None)
            return self._transaction(park)[0]
        raw = failure = None
        try:
            raw = client.call(sid)
        except Exception as exc:
            failure = _get_failure(exc)
            if after != HELD:
                return xml() if failure == ABSENT else stored(config_id, bearer, params)

        def answer(env):
            config = authentic_config(env)
            return (env['connect.apidaze.inbound']._ring(config, number_id, sid, raw, after, failure)
                    if config else (xml(), None))
        script, rec_id = self._transaction(answer)
        if script == STORED:
            return stored(config_id, bearer, params)
        if rec_id:
            self.env['connect.apidaze.inbound']._emit_row(rec_id)
        return script

    def _fenced_from_dialing(self):
        """Whether a dial may no longer be asked for on this call."""
        self.ensure_one()
        return bool(self.stop or self.consumed or self.state == 'completed'
                    or self.expires < fields.Datetime.now())

    def _fence_undialed(self):
        """A call nobody told to dial never will be, so the carrier is told to end it.

        A call that was told to dial is left alone: once it is past its answer window,
        being up is its normal life, and only its deadline ends it.
        """
        self.ensure_one()
        if self.state in ('unknown', 'accepted'):
            self.write({'stop': True, 'consumed': True, 'state': 'cancel_pending'})

    def _note_ending(self, ending):
        """Write down the first ending a fetch claims, and look at the call sooner because of it."""
        self.ensure_one()
        if ending and not self.untrusted_ending:
            self.untrusted_ending = ending
        if ending and self.state == 'dialing':
            self._look_at_call()

    def _look_at_call(self, seconds=0):
        cron = self.env.ref('connect_apidaze.cron_poll_calls', raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger(fields.Datetime.now() + timedelta(seconds=seconds))

    def _admit_fetch(self, sid, ending):
        """Under the row lock: the client this fetch may use for one GET, or None for none."""
        self.ensure_one()
        fenced = self._fenced_from_dialing()
        # Late correlation is bounded independently of permission to dial.
        if fenced and (self.sid or fields.Datetime.now() > self.expires + timedelta(hours=24)):
            if ending and self.sid == sid:
                self._note_ending(ending)
            self._fence_undialed()
            return None
        if ending:
            # Whatever it means, a fetch that says the call is ending never gets a dial.
            self.consumed = True
            fenced = True
        if self.sid and self.sid != sid:
            return None
        stage = 'late' if fenced else 'answer' if self.sid else 'first'
        counts = dict(self.stage_fetches or {})
        if counts.get(stage, 0) >= STAGE_FETCHES:
            return None
        config = self.config_id
        if not config._script_get_allowed():
            return None
        counts[stage] = counts.get(stage, 0) + 1
        self.write({'stage_fetches': counts, 'verification_attempts': self.verification_attempts + 1})
        try:
            return self._custody_client(SCRIPT_GET_BUDGET)
        except Exception:
            return None

    def _answer_fetch(self, sid, raw, ending):
        """Under the row lock again, with what the carrier said: everything may have changed.

        A verified answer on the SIP phone dials the number, once. What the read shows of the leg is kept as words in `leg_seen`.
        """
        self.ensure_one()
        if self.sid and self.sid != sid:
            return xml()
        fenced = self._fenced_from_dialing()
        if fenced and self.sid:
            # Includes a fetch that lost the race to one that dialed: that call stays up.
            self._fence_undialed()
            return xml()
        seen = leg_seen(raw, sid, self.endpoint)
        seen['nonce'] = nonce_seen(raw, self.nonce_hash)
        if self._leg_untied(raw, sid, seen):
            return self._leg_refused(sid, seen)
        if not verified_call(raw, sid, self.nonce_hash, self.endpoint, answered=False):
            _logger.warning('APIdaze call %s: the call read could not be tied to this call (call %s, value %s, phone %s)',
                            self.id, seen['call'], seen['nonce'], seen['endpoint'])
            return xml()
        self.write({'sid': sid, 'leg_seen': self._leg_words(seen)})
        self._note_ending(ending)
        if fenced:
            # A live call nobody knew about, on a row that may have been closed for having none.
            self.write({'stop': True, 'consumed': True, 'state': 'cancel_pending',
                        'ending': False, 'ended_at': False, 'ledger_done': False})
            return xml()
        if not verified_call(raw, sid, self.nonce_hash, self.endpoint):
            return xml()
        if not self._ordinary_script_allowed():
            return xml()
        return self._dial_ordinary()

    @staticmethod
    def _leg_words(seen):
        """The three words a call read says of its leg, and nothing else."""
        return {key: seen[key] for key in ('call', 'nonce', 'endpoint')}

    def _leg_untied(self, raw, sid, seen):
        """Whether the read names this call and shows its leg to be someone else's, before anything is recorded.

        A read that carries another one-time value is another call's. A SIP leg is also refused when it
        carries no one-time value and does not show this phone's user part: the leg's fields are not judged
        as drift until a live SIP leg has been tied to a row. A read that does not name the call at all is
        left to the drift check, because every call would fail it.
        """
        if seen['call'] != 'matched':
            return False
        return seen['nonce'] == 'other' or not verified_call(raw, sid, self.nonce_hash, self.endpoint, answered=False)

    def _leg_refused(self, sid, seen):
        """The read did not tie this leg to the row: refuse it.

        A call this row has not yet pinned is refused quietly and nothing is written, so a fetch
        naming someone else's call cannot end this one or turn calling off. Once this row is pinned
        to that call, the refusal is loud: the person sees it fail, and the call is fenced and ended.
        """
        self.ensure_one()
        _logger.warning('APIdaze call %s: the call read could not be tied to this call (call %s, value %s, phone %s)',
                        self.id, seen['call'], seen['nonce'], seen['endpoint'])
        if self.sid != sid:
            return xml()
        self.leg_seen = self._leg_words(seen)
        self._publish_state('failed', 'unconfirmed')
        self._fence_undialed()
        return xml()

    def _dial_ordinary(self):
        """The SIP phone answered: tell the carrier to ring the other number, once."""
        self.ensure_one()
        config = self.config_id
        self.write({'answered_at': fields.Datetime.now(), 'consumed': True, 'state': 'dialing'})
        self._publish_state('first_leg_answered')
        self._look_at_call(FIRST_LOOK_SECONDS)
        return xml(self.destination, min(self.duration_limit, config._talk_seconds()), self.caller,
                   ring=config.ring_limit)

    def _dial_authorized(self):
        """Whether administrative authority still holds for a dial instruction now.

        Every callback rechecks it, so revoking the owner, endpoint or configuration
        after the claim stops the script before it dials.
        """
        self.ensure_one()
        endpoint, config, owner = self.endpoint_id, self.config_id, self.user_id
        return bool(self._endpoint_cleared() and endpoint.user_id == owner
                    and endpoint.config_id == config
                    and config.company_id == self.company_id
                    and owner.active and not owner.share
                    and self.company_id in owner.company_ids
                    and self._line_authorized()
                    and endpoint.company_id == self.company_id
                    and self._destination_allowed()
                    and endpoint.identity == self.endpoint
                    and config.enabled and config.callback_ready
                    and self._calling_turned_on()
                    and owner.has_group('connect.group_user')
                    and self._caller_allowed())

    def _endpoint_cleared(self):
        """Whether the phone that rings first is one an administrator approved."""
        self.ensure_one()
        return bool(self.endpoint_id.approved)

    def _caller_allowed(self):
        """Whether this call's owner may still call from its caller ID."""
        self.ensure_one()
        return self.caller in self.config_id._caller_ids_for(self.user_id, self.endpoint_id)

    def _line_authorized(self):
        """Whether the owner still holds the line this call is on."""
        self.ensure_one()
        return self.config_id._line_held_by(self.user_id)

    def _calling_turned_on(self):
        """Whether this application may place this call now."""
        self.ensure_one()
        return self.config_id._dialing_on()

    def _destination_allowed(self):
        """Whether the destination policy still allows this call."""
        self.ensure_one()
        return not self.config_id._dial_refusal(self.destination, self.endpoint_id)

    def _ordinary_script_allowed(self):
        """Whether an ordinary call may still dial or stay up. Calling turned on is not required."""
        self.ensure_one()
        endpoint, config, owner = self.endpoint_id, self.config_id, self.user_id
        return bool(endpoint.approved and endpoint.user_id == owner
                    and endpoint.config_id == config
                    and config.company_id == self.company_id
                    and owner.active and not owner.share
                    and self.company_id in owner.company_ids
                    and self._line_authorized()
                    and endpoint.company_id == self.company_id
                    and self._destination_allowed()
                    and endpoint.identity == self.endpoint
                    and config.enabled and config.callback_ready and config.callback_hash
                    and owner.has_group('connect.group_user')
                    and self._caller_allowed())

    def _live_refusal(self):
        """The words that stop a change to this call now, or None. Call holding its row lock."""
        self.ensure_one()
        if self.state != 'dialing' or self.stop or not self.sid:
            return NOT_LIVE
        return None

    def _fence_cancel(self):
        """Commit the stop fence a cancel holds before any cleanup request."""
        if self.state != 'completed':
            self.write({'stop': True, 'consumed': True, 'state': 'cancel_pending'})

    def _custody_client(self, budget=None):
        """The client for a call already placed. Ending a call never asks whether calling is on."""
        self.ensure_one()
        kwargs = {'budget': budget} if budget else {}
        return self.config_id._client(self.endpoint_id, self.user_id, allow_disabled=True, **kwargs)

    def _publish_state(self, state, reason_code='', since=None):
        """Tell the person's browsers how this call is going. Neutral codes, and no number."""
        self.ensure_one()
        self.env['connect.settings'].sudo()._notify_call_state(self.user_id.id, {
            'call_ref': self.key, 'line_key': self.config_id._line_key(), 'state': state,
            'reason_code': reason_code, 'since': since})

    def _finish(self, ending):
        """Close this call, and tell the person. Only `gone` says the carrier confirmed anything."""
        self.ensure_one()
        self.write({'state': 'completed', 'consumed': True, 'ending': ending,
                    'ended_at': self.ended_at or fields.Datetime.now()})
        if ending == 'gone':
            self._publish_state('ended', 'normal')
        elif ending == 'never_named' and self.post_outcome == 'acknowledged' and not self.stop:
            # Known only by the deadline: no script fetch ever came for this call.
            self._publish_state('failed', 'own_phone_no_answer')
        else:
            self._publish_state('failed', 'unconfirmed')

    @api.model
    def _cleanup_row(self, find):
        """Ask the carrier to end every leg of a call, holding no row lock while it answers.

        `find(env)` gives the locked row. Children are journaled before any DELETE, and
        only GETs that answer absent complete the call: a DELETE alone proves nothing.
        """
        def start(env):
            rec = find(env)
            if not rec.sid or rec.state == 'completed':
                return None
            return rec._custody_client(), rec.sid
        plan = self._transaction(start)
        if not plan:
            return self._transaction(lambda env: find(env)._result())
        client, sid = plan
        try:
            found, complete = _children(client, sid), True
        except ProviderError:
            found, complete = [], False

        def journal(env):
            rec = find(env)
            rec.children = sorted(set((rec.children or []) + found))
            return list(rec.children or [])
        # Journal is COMMITTED before any destructive request, even on partial discovery.
        legs = self._transaction(journal)
        receipts = {}
        for leg in legs + [sid]:
            try:
                client.hangup(leg)
                receipts[leg] = 'delete_acknowledged'
            except ProviderError:
                complete = False
            try:
                client.call(leg)
                complete = False
            except ProviderError as exc:
                if exc.code == 'absent':
                    receipts[leg] = 'absent'
                else:
                    complete = False
        try:
            found = _children(client, sid)
            # New children are journaled now; the next cleanup handles them.
            if found:
                complete = False
        except ProviderError:
            found, complete = [], False

        def record(env):
            rec = find(env)
            rec.children = sorted(set((rec.children or []) + found))
            rec.cleanup_receipts = dict(rec.cleanup_receipts or {}, **receipts)
            if rec.state != 'completed':
                if complete:
                    rec._finish('gone')
                else:
                    rec._publish_state('unknown')
            return rec._result()
        return self._transaction(record)

    @api.model
    def _cleanup_owned(self, key, company_id):
        result = self._cleanup_row(lambda env: env[self._name]._owned(key, company_id))
        self._publish_owned(key, company_id)
        return result

    @api.model
    def _publish_owned(self, key, company_id):
        try:
            self._transaction(lambda env: env[self._name]._owned(key, company_id)._emit())
        except Exception:
            # Cleanup receipts already committed. Explicit reconcile can retry ledger only.
            pass

    def _clock_seconds(self):
        """How long this call ran on Connect's clock, from pick-up. Zero if it never got that far."""
        self.ensure_one()
        if not self.answered_at:
            return 0
        return max(0, int(((self.ended_at or fields.Datetime.now()) - self.answered_at).total_seconds()))

    def _ledger_ending(self):
        """The core status of a closed call, and any error to go with it."""
        self.ensure_one()
        if self.ending == 'unconfirmed':
            return 'failed', {'error_code': 'unconfirmed',
                              'error_message': 'Connect closed this call without the carrier confirming how it ended.'}
        return ('completed' if self.answered_at else 'canceled'), None

    def _emit(self):
        """Populate all legs before terminal aggregation in paired core 8bb744ce."""
        self.ensure_one()
        if not self.sid or self.ledger_done or self.state not in ('dialing', 'completed'):
            return
        calls = self.env['connect.call'].sudo().with_context(connect_tool_id=self.tool_id.id)
        seconds = self._clock_seconds()
        channels = []
        for sid in [self.sid] + list(self.children or []):
            channel = self.env['connect.channel'].sudo().process_channel_event({
                'sid': sid, 'parent_sid': self.sid if sid != self.sid else False,
                'caller': self.caller, 'called': self.destination,
                'to': self.endpoint if sid == self.sid else self.destination,
                'caller_pbx_user_id': self.user_id.connect_user.id if sid == self.sid else False,
                'status': 'in-progress', 'call_type': 'phone',
                'technical_direction': 'outbound-api' if sid == self.sid else 'outbound-dial',
                'duration': seconds,
            })
            channel.apidaze_intent_id = self
            call_id = calls.process_call_event(channel)
            if not call_id:
                raise ValidationError(_('Core ledger did not accept the channel.'))
            channel.call.apidaze_intent_id = self
            channels.append(channel)
        if self.state == 'completed':
            status, error = self._ledger_ending()
            for channel in channels:
                channel.status = status
                calls.process_call_event(channel, error)
            self.write({'ledger_done': True, 'ledger_waiting': False})

    @api.model
    def _cancel(self, key, company_id):
        def stop(env):
            rec = env[self._name]._owned(key, company_id)
            rec._fence_cancel()
            if not rec.sid and rec.state != 'completed':
                # Nothing names this call yet, so nothing can end it, and the fence hangs up on it.
                rec._publish_state('ended', 'own_phone_may_ring')
            return rec._result()
        result = self._transaction(stop)  # Durable fence before DELETE or errors.
        if result['state'] == 'completed':
            self._publish_owned(key, company_id)
            return result
        return self._cleanup_owned(key, company_id)

    @api.model
    def _reconcile(self, key, company_id, candidate_sid=None):
        def find(env):
            return env[self._name]._owned(key, company_id)

        def candidate(env):
            rec = find(env)
            if candidate_sid and not rec.sid and rec.state != 'completed':
                return rec._custody_client(), call_uuid(candidate_sid)
            return None
        plan = self._transaction(candidate)
        if plan:
            client, sid = plan
            raw = client.call(sid)

            def attach(env):
                rec = find(env)
                # A candidate from the panel is pinned only on the one-time value: the user part alone,
                # which a carrier-driven fetch may rely on, is shared by every call to that phone.
                if not (verified_call(raw, sid, rec.nonce_hash, rec.endpoint, answered=False)
                        and nonce_seen(raw, rec.nonce_hash) == 'matched'):
                    raise AccessError(_('Call does not match this originate intent.'))
                if not rec.sid:
                    rec.sid = sid
            self._transaction(attach)
        self._poll_row(find)
        result = self._transaction(lambda env: find(env)._result())
        if result['state'] == 'cancel_pending':
            return self._cleanup_owned(key, company_id)
        self._publish_owned(key, company_id)
        return result

    # What runs on its own. It never asks whether calling is turned on, and reads from the
    # carrier only where credentials exist.
    @api.model
    def _poll_row(self, find):
        """Ask the carrier whether a call is still there. Returns whether the ledger has news."""
        def start(env):
            rec = find(env)
            if rec.stop or not rec.sid or rec.state == 'completed':
                return None
            return rec._custody_client(), rec.sid, list(rec.children or [])
        plan = self._transaction(start)
        if not plan:
            return False
        client, sid, known = plan
        try:
            legs, there = _still_there(client, sid, known)
        except ProviderError:
            return False

        def record(env):
            rec = find(env)
            rec.children = legs
            if rec.stop or rec.state == 'completed':
                return False
            if not there:
                rec._finish('gone')
                return True
            if rec.state == 'dialing' and not rec.in_call_told:
                # Nothing tells Connect whether the other number answered, so it never says it did.
                rec.in_call_told = True
                rec._publish_state('in_call', 'far_end_unknown', since=rec.answered_at)
                return True
            return False
        return self._transaction(record)

    @api.model
    def _emit_row(self, rec_id):
        """Write a call to the ledger. A failure hands it to the replay: the call is what matters."""
        try:
            self._transaction(lambda env: env[self._name]._row(rec_id)._emit())
        except Exception as exc:
            _logger.warning('APIdaze intent %s not written to the call ledger: %s', rec_id, type(exc).__name__)
            self._ledger_failed(rec_id)

    @api.model
    def _due(self, domain, needs_credentials=True):
        """The ordinary calls to look at in this run, oldest first."""
        if self.env['ir.config_parameter'].sudo().get_param('database.is_neutralized'):
            return []
        rows = self.sudo().search(domain, order='id', limit=CRON_BATCH)
        if needs_credentials:
            saved = {config: config._credentials_saved() for config in rows.config_id}
            rows = rows.filtered(lambda rec: saved[rec.config_id])
        return rows.ids

    @api.model
    def _each(self, ids, work):
        """Work on calls one at a time, so that one bad call or a slow carrier stops only itself."""
        started = time.monotonic()
        for rec_id in ids:
            if time.monotonic() - started > CRON_SECONDS:
                return  # The rest wait for the next run.
            try:
                work(rec_id)
            except Exception as exc:
                _logger.warning('APIdaze intent %s not looked at: %s', rec_id, type(exc).__name__)

    @api.model
    def _cron_poll_calls(self):
        """Poller: notice calls that have ended, and write an ended call the ledger has not been asked for."""
        def look(rec_id):
            if self._poll_row(lambda env: env[self._name]._row(rec_id)):
                self._emit_row(rec_id)
        self._each(self._due([('sid', '!=', False),
                              ('state', 'in', ('unknown', 'accepted', 'dialing')), ('stop', '=', False)]), look)
        self._each(self._due([
            ('sid', '!=', False), ('state', '=', 'completed'), ('ledger_done', '=', False),
            ('ledger_waiting', '=', False), ('ended_at', '>', fields.Datetime.now() - timedelta(hours=24))],
            needs_credentials=False), self._emit_row)
        self.env['connect.apidaze.inbound']._cron_look()

    @api.model
    def _cron_replay_ledger(self):
        """Write the calls the history has not taken, however long ago.

        A call that keeps failing waits out its backoff and is given up at the last attempt, so it neither
        takes the batch from the calls behind it nor is tried forever.
        """
        self._each(self._due([('sid', '!=', False), ('state', '=', 'completed'), ('ledger_done', '=', False),
                              ('ledger_waiting', '=', True), *self._ledger_ready()],
                             needs_credentials=False), self._emit_row)
        inbound = self.env['connect.apidaze.inbound']
        self._each(inbound._due([('state', '=', 'closed'), ('ledger_done', '=', False),
                                 ('ledger_waiting', '=', True), *inbound._ledger_ready()],
                                needs_credentials=False), inbound._emit_row)

    @api.model
    def _cron_reap_calls(self):
        """Reaper: tell the carrier to end calls past their limits, until it says they are gone."""
        now = fields.Datetime.now()

        def reap(rec_id):
            def find(env):
                return env[self._name]._row(rec_id)
            self._transaction(lambda env: find(env)._fence_cancel())
            self._cleanup_row(find)
            self._emit_row(rec_id)
        self._each(self._due([
            ('sid', '!=', False), ('state', '!=', 'completed'),
            '|', '|', '|', ('state', '=', 'cancel_pending'), ('deadline', '<', now),
            '&', ('deadline', '=', False), ('expires', '<', now - timedelta(hours=1)),
            '&', ('state', 'in', ('unknown', 'accepted')), ('expires', '<', now),
        ]), reap)

    @api.model
    def _cron_watch_calls(self):
        """Watchdog: close what can no longer be confirmed, so one call cannot stop a person calling.

        It asks the carrier nothing, so it also runs where credentials are gone. A call
        closed with no name is reopened if its fetch still turns up, and then reaped.
        """
        now = fields.Datetime.now()
        give_up = now - timedelta(seconds=WATCHDOG_GRACE)

        def close(ending):
            def run(rec_id):
                def write(env):
                    rec = env[self._name]._row(rec_id)
                    if rec.state != 'completed':
                        rec._finish(ending)
                self._transaction(write)
                if ending == 'unconfirmed':
                    _logger.warning('APIdaze intent %s closed: the carrier never confirmed it ended', rec_id)
                    self._emit_row(rec_id)
            return run
        self._each(self._due([
            ('sid', '=', False), ('state', '!=', 'completed'),
            ('expires', '<', now - timedelta(seconds=NO_CALL_GRACE)),
        ], needs_credentials=False), close('never_named'))
        self._each(self._due([
            ('sid', '!=', False), ('state', '!=', 'completed'),
            '|', ('deadline', '<', give_up),
            '&', ('deadline', '=', False), ('expires', '<', give_up - timedelta(hours=1)),
        ], needs_credentials=False), close('unconfirmed'))
        self.env['connect.apidaze.inbound']._cron_watch()
