from datetime import timedelta
import logging
import secrets
import time

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from ..tools import words
from ..tools.client import SCRIPT_GET_BUDGET, Client, ProviderError
from ..tools.policy import (
    CONFIRM_RETRY, CONFIRM_SECONDS, DEADLINE_GRACE, HELD_GRACE, HOLD_SECONDS, JOIN_SECONDS, STAGE_FETCHES,
    STORED_FORWARDS_PER_HOUR, WATCHDOG_GRACE, conference, hold,
    in_room, inbound_caller, inbound_step, park, parked_inbound, ring_room, ringing_inbound, stored_route,
    takes_message, token, verified_inbound, voicemail as voicemail_script, xml)
from ..tools.route import falls_through, next_stage, ring_seconds
from .number import ASSIGNED_PERSON
from .intent import ABSENT, CRON_BATCH, HELD, NOT_YET, STORED, _still_there

_logger = logging.getLogger(__name__)

RINGING = 'Ringing your phone'
UNKNOWN_CALLER = 'Unknown caller'
# The least time between two looks at the carrier that a person's panel may ask for on one call, in seconds.
LOOK_SECONDS = 3
# What a fetch asks of a parked call that left its bounded room before the look decided it: to go back, once a
# GET says the caller is there.
PARKED = 'parked'


class Inbound(models.Model):
    _name = 'connect.apidaze.inbound'
    _inherit = ['connect.apidaze.ledger.retry']
    _description = 'An incoming call: parked until the carrier confirms it, then the phones it rang'
    _order = 'id desc'
    _rec_name = 'sid'

    config_id = fields.Many2one(
        'connect.apidaze.config', string='Application', required=True, readonly=True, index=True,
        ondelete='restrict', help='The application the call came in on.')
    company_id = fields.Many2one(
        'res.company', required=True, readonly=True, index=True, ondelete='restrict',
        help='The company of the application. Only this company sees the call.')
    tool_id = fields.Many2one(
        'connect.tool', string='Line', required=True, readonly=True, ondelete='restrict',
        help='The line this call came in on.')
    number_id = fields.Many2one(
        'connect.apidaze.number', string='Number called', required=True, readonly=True, ondelete='restrict',
        help='The number on the application that the carrier says was called.')
    user_id = fields.Many2one(
        'res.users', string='First person rung', readonly=True, ondelete='restrict',
        help='The first person whose phone Connect asked the carrier to ring. Empty when a callflow only forwarded.')
    endpoint_id = fields.Many2one(
        'connect.apidaze.endpoint', string='First phone rung', readonly=True, ondelete='restrict',
        help='The first approved SIP phone Connect asked the carrier to ring.')
    rung_user_ids = fields.Many2many(
        'res.users', 'connect_apidaze_inbound_rung_rel', 'inbound_id', 'user_id', string='Everyone rung', readonly=True,
        help='Everyone whose phone Connect asked the carrier to ring on this call, at any step.')
    ringing_user_ids = fields.Many2many(
        'res.users', 'connect_apidaze_inbound_ringing_rel', 'inbound_id', 'user_id', string='Ringing in the browser',
        readonly=True,
        help="The people this call's browser ring rings, on the step it is on. Only they may accept or decline it. "
             'Someone an earlier step rang is not among them.')
    callflow_id = fields.Many2one(
        'connect.apidaze.callflow', string='Call Flow', readonly=True, ondelete='set null',
        help='The callflow this call followed. Empty when the number had none.')
    route = fields.Json(
        readonly=True,
        help='The steps this call walks, fixed when it first rang, so changing a callflow never '
             'moves a call already on it. Connect holds this, and no script fetch can name a step.')
    stage = fields.Integer(
        string='Step reached', default=0, readonly=True,
        help='Where in its steps this call has got to, counting from nought.')
    stage_fetches = fields.Integer(
        default=0, readonly=True,
        help='How many times the carrier has been asked about this call to move it past this step.')
    forward_legs = fields.Integer(
        default=0, readonly=True, help='How many numbers outside Connect this call was forwarded to.')
    forwarded_at = fields.Datetime(
        readonly=True, help='When this call was last forwarded. Forwards count toward the daily limit.')
    forwarded_to = fields.Char(
        readonly=True, help='The number this call was last forwarded to.')
    sid = fields.Char(
        string='Call UUID', required=True, readonly=True, copy=False,
        help='The call the carrier named, confirmed by a read before anyone is rung. One call has one row.')
    caller = fields.Char(
        readonly=True, help='Who the carrier says is calling. Empty when it named nobody in a form Connect can read.')
    state = fields.Selection(
        [('parked', 'Waiting for the carrier'), ('open', 'Open'), ('closed', 'Closed')],
        required=True, readonly=True, default='open', index=True,
        help='Waiting for the carrier while a parked caller hears ringing and nobody is rung yet; then open until '
             'the carrier says the call is gone, or Connect gives up asking.')
    ending = fields.Selection(
        [('gone', 'The carrier no longer has the call'),
         ('unconfirmed', 'Closed without an answer from the carrier'),
         ('refused', 'The carrier never confirmed this call, so nobody was rung'),
         ('stored', "Connect could not answer the carrier, so the number's stored route rang it")],
        string='How Connect knows it ended', readonly=True,
        help='Only the first says the carrier confirmed anything. A refused call, and one the stored route took '
             'before it rang, is not in the history.')
    deadline = fields.Datetime(
        required=True, readonly=True,
        help='When Connect stops waiting and asks the carrier to end this call: the ring limit and '
             'the talk limit, added up when the phone was rung.')
    ended_at = fields.Datetime(
        string="Ended (Connect's clock)", readonly=True,
        help="When Connect first saw the call had ended, or closed it. It can be minutes after the "
             "call really ended, so a duration from it is Connect's clock, not the carrier's bill.")
    children = fields.Json(
        default=lambda self: [], readonly=True,
        help='Other legs the carrier has named for this call, journaled so they can be ended too.')
    untrusted_ending = fields.Char(
        string='What the script fetch said (unchecked)', readonly=True,
        help='What a script fetch said about how the call ended. Anyone holding the script address '
             'could send it, so nothing relies on it.')
    ledger_done = fields.Boolean(
        default=False, readonly=True, help='Whether the call history has this call in its final form.')
    ledger_waiting = fields.Boolean(
        default=False, readonly=True,
        help='Whether the call history has not taken this call yet, because a write failed. '
             'The hourly replay writes it.')
    voicemail = fields.Boolean(
        default=False, readonly=True,
        help='Whether this call asked the caller to leave a message instead of ringing a phone.')
    stored_at = fields.Datetime(
        string='Stored route since', readonly=True, copy=False,
        help="When Connect could not answer the carrier for this call and the number's stored route took it. "
             'Every later fetch for the call is answered from the stored route, so a dial nobody took still '
             'takes a message.')

    ring_ref = fields.Char(
        string='Ring reference', readonly=True, copy=False, index=True,
        help='The name the phone panel knows this ring by. Set only when the call rings browser seats. '
             'It is not a secret and grants nothing: every request that carries it is checked against the person.')
    ring_ends = fields.Datetime(
        string='Ring ends', readonly=True, copy=False,
        help='When ringing browser seats stops. An unanswered call past it is ended, and a call everyone '
             'has declined has it set to the moment the last one declined.')
    room = fields.Char(
        readonly=True, copy=False,
        help='The private conference the caller waits in, and the answering browser joins. It never leaves the server.')
    answered_user_id = fields.Many2one(
        'res.users', string='Answered by', readonly=True, ondelete='restrict',
        help='The person whose browser joined the call. Empty while it rings, and when nobody answered.')
    answered_at = fields.Datetime(
        readonly=True, copy=False,
        help="When a browser joined the call, on Connect's clock. The call's length counts from here.")
    declined_user_ids = fields.Many2many(
        'res.users', 'connect_apidaze_inbound_declined_rel', 'inbound_id', 'user_id', string='Declined by',
        readonly=True, help='The people who pressed Decline while their browser rang for this call.')
    join_ids = fields.One2many(
        'connect.apidaze.join', 'inbound_id', string='Passes', readonly=True,
        help='The one-time passes made for browsers to join this call.')
    looked_at = fields.Datetime(
        readonly=True, copy=False,
        help='When a person\'s panel last made Connect ask the carrier about this call, so that a panel cannot '
             'ask more often than every few seconds.')

    _sid_unique = models.Constraint('UNIQUE(sid)', 'This call is already being answered.')
    _ring_ref_unique = models.Constraint('UNIQUE(ring_ref)', 'A ring has its own reference.')

    # The script fetch. The caller has checked the bearer.
    @api.model
    def _admit_fetch(self, config, called, sid, ending):
        """The client this fetch may use for one GET, and the number row it claims, or None.

        Everything here costs the carrier nothing, so all of it comes before the rate limit.
        """
        known = self.sudo().search([('sid', '=', sid)], limit=1)
        if known:
            # A call the stored route took stays on it, so its next fetch is answered as a fault's would be.
            if known.config_id == config and known.stored_at:
                return None, known.number_id.id, STORED
            if known.config_id == config and known.state == 'open':
                known._note_ending(ending)
                return known._admit_next(called, ending)
            if known.config_id == config and known.state == 'parked':
                return known._admit_parked(called, ending) if known.room else known._admit_held(called, ending)
            return None
        # Whatever it means, a fetch that says the call is ending never gets a dial.
        if ending or not config._line_ready():
            return None
        number = config._number_rows().filtered(lambda row: row.e164 == called)
        if not number or next_stage(number._inbound_stages(number._inbound_route())) is None:
            return None
        if self.env['connect.apidaze.intent'].sudo().search_count([('sid', '=', sid)], limit=1):
            return None
        if not config._script_get_allowed():
            return None
        try:
            return Client(*config._credentials(), budget=SCRIPT_GET_BUDGET), number.id, None
        except Exception:
            return None

    @api.model
    def _park(self, config, number_id, sid):
        """A call's first fetch: hold the caller and ring nobody yet.

        The carrier cannot be asked about a call before its script has answered it, so the script comes
        first. Neither script dials anything. A first step of browsers only parks the caller in a room only
        this row holds, so a forged fetch costs a conference with nobody in it, and the look confirms the
        call before anyone is rung (`_confirm`). Any other first step holds the caller (`policy.hold`), and
        the carrier's next fetch rings it once a GET confirms the call (`_ring`, HELD).

        (script, row id). The row id is None when nothing was written.
        """
        number = self.env['connect.apidaze.number'].sudo().browse(number_id).exists()
        if not number or number.config_id != config or not config._line_ready():
            return xml(), None
        route = number._inbound_route()
        stages = number._inbound_stages(route)
        index = next_stage(stages)
        if index is None:
            return xml(), None
        stage = stages[index]
        browsers = bool(stage.browsers and not (stage.phones or stage.forward or stage.voicemail))
        # Two fetches for one call: the second waits here, then finds the first one's row.
        self.env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', [16828, config.id])
        if (self.sudo().search_count([('sid', '=', sid)], limit=1)
                or self.env['connect.apidaze.intent'].sudo().search_count([('sid', '=', sid)], limit=1)):
            return xml(), None
        deadline = fields.Datetime.now() + timedelta(seconds=CONFIRM_SECONDS)
        rec = self.sudo().create({
            'config_id': config.id, 'company_id': config.company_id.id, 'tool_id': config.tool_id.id,
            'number_id': number.id, 'sid': sid, 'route': route, 'callflow_id': number.callflow_id.id,
            'state': 'parked', 'room': browsers and secrets.token_hex(16), 'deadline': deadline,
        })
        number._store_route()
        if browsers:
            rec._look_at()
            if index == len(stages) - 1:
                return park(rec.room), rec.id
            # A step comes after this one, so the room lets the caller go once the confirmation window is
            # over. The carrier's next fetch times the rest of the ring from the confirmation (`_ring_fetched`),
            # or puts the caller back while the look has not decided (`_park_again`).
            return ring_room(rec.room, CONFIRM_SECONDS), rec.id
        # Only a fetch that never comes leaves a held call to the look, once its window and grace are over.
        rec._look_at(deadline + timedelta(seconds=HELD_GRACE))
        return hold(), rec.id

    @api.model
    def _confirm(self, rec_id):
        """Read a parked call once, and ring its browsers only when the carrier says it is real.

        Real is a live call from a trunk, held in this row's room. Until the script has reached the
        carrier a read may say absent, so a read that does not pass is asked again until the window
        ends. A read that passes rings, however late. A call held in its room that is refused is
        ended, since it is the one Connect parked. No lock is held while the carrier answers.

        True once the row is decided, False while it waits.
        """
        transaction = self.env['connect.apidaze.intent']._transaction

        def start(env):
            rec = env[self._name]._row(rec_id)
            # A held call rings on the carrier's next fetch, never here.
            if rec.state != 'parked' or not rec.room:
                return None
            return (Client(*rec.config_id._credentials(), budget=SCRIPT_GET_BUDGET), rec.sid, rec.room,
                    rec.deadline <= fields.Datetime.now())
        plan = transaction(start)
        if not plan:
            return True
        client, sid, room, late = plan
        try:
            raw = client.call(sid)
        except ProviderError:
            raw = None
        real = parked_inbound(raw, sid, room)
        if not real and not late:
            return False

        def ring(env):
            rec = env[self._name]._row(rec_id)
            if rec.state != 'parked':
                return None
            stages = rec._stages()
            index = next_stage(stages)
            stage = stages[index] if index is not None else None
            if (not rec.config_id._line_ready() or not stage or not stage.browsers or stage.phones
                    or stage.forward or stage.voicemail):
                return False
            rec.write({'state': 'open', 'caller': inbound_caller(raw)})
            rec._take_stage(stages, index)
            return True
        rang = transaction(ring) if real else False
        if rang:
            self._emit_row(rec_id)
        if rang is not False:
            return True
        if in_room(raw, sid, room):
            try:
                client.hangup(sid)
            except ProviderError:
                pass  # The caller hears the park end at the carrier's own limit; nobody was rung.

        def refuse(env):
            rec = env[self._name]._row(rec_id)
            if rec.state == 'parked':
                rec._refuse()
        transaction(refuse)
        return True

    @api.model
    def _confirm_parked(self, rec_ids):
        """Read every parked call each round, CONFIRM_RETRY seconds apart, until each is decided.

        The park's own trigger starts this as soon as the park commits, and a cron trigger set for a
        later second waits for the cron's next minute, so the waiting happens here. Each row's window
        is CONFIRM_SECONDS from its park, so a run ends within that, and never runs past it with rows
        still waiting: those are left for the next run, and the watchdog closes what none decides.
        """
        each = self.env['connect.apidaze.intent']._each
        waiting = list(rec_ids)
        stop = time.monotonic() + CONFIRM_SECONDS + CONFIRM_RETRY
        while waiting and time.monotonic() < stop:
            decided = set()
            each(waiting, lambda rec_id: self._confirm(rec_id) and decided.add(rec_id))
            waiting = [rec_id for rec_id in waiting if rec_id not in decided]
            if waiting:
                time.sleep(CONFIRM_RETRY)

    def _refuse(self):
        """Close a parked call the carrier never confirmed. It rang nobody, so it is not in the history."""
        self.ensure_one()
        self._close('refused')
        self.ledger_done = True

    @api.model
    def _refuse_held(self, rec_id):
        """Refuse a held call whose next fetch never came in its window and grace. Its caller's next fetch is hung up
        on."""
        def refuse(env):
            rec = env[self._name]._row(rec_id)
            if rec.state == 'parked' and not rec.room and rec._held_over():
                rec._refuse()
        self.env['connect.apidaze.intent']._transaction(refuse)

    @api.model
    def _stored_call(self, config_id, called, sid, ending, route):
        """The script the number's stored ROUTE answers this fetch with, the call written down as the route's.

        A call it takes is marked, so its later fetches are answered the same way once Connect can answer again
        (`_admit_fetch`). A call with no row gets a closed one, counted like a GET so that a fetch with the bearer
        cannot write rows without bound. A call Connect already ended, or one with no row that claims an ending,
        is answered and not written down, and its forward does not ring. Nothing here asks the carrier, so the
        locks are held to the end.
        """
        config = self.env['connect.apidaze.config'].sudo().browse(config_id).exists()
        number = config and config._number_rows().filtered(lambda row: row.e164 == called)
        if not number:
            return stored_route(called, route, ending, False)
        # The same two locks as a fetch that rings, in the same order: one row per call, one daily limit.
        self.env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', [16828, config.id])
        self.env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', [16827, config.id])
        known = self.sudo().search([('sid', '=', sid)], limit=1)
        if known and (known.config_id != config or (known.state == 'closed' and not known.stored_at)):
            return stored_route(called, route, ending, False)
        if known:
            rec = self._row(known.id)
        elif ending or not config._script_get_allowed():
            return stored_route(called, route, ending, False)
        else:
            now = fields.Datetime.now()
            rec = self.sudo().create({
                'config_id': config.id, 'company_id': config.company_id.id, 'tool_id': config.tool_id.id,
                'number_id': number.id, 'sid': sid, 'route': number._inbound_route(),
                'callflow_id': number.callflow_id.id, 'state': 'closed', 'ending': 'stored', 'ended_at': now,
                'deadline': now, 'ledger_done': True,
            })
        script = stored_route(called, route, ending, not ending and rec._stored_forward(route.get('forward')))
        rec._take_stored(message=takes_message(script))
        return script

    def _stored_forward(self, forward):
        """Whether the stored route may forward this call to FORWARD now, counting the leg if so.

        A forward is a leg like any other: it passes the destination policy and the daily limit, counts in
        `_calls_today`, and rings at most STORED_FORWARDS_PER_HOUR times an hour per application. The caller
        holds the daily limit's lock.
        """
        self.ensure_one()
        config = self.config_id
        if not forward or config._forward_refusal(forward):
            return False
        hour_ago = fields.Datetime.now() - timedelta(hours=1)
        ((legs,),) = self.sudo()._read_group(
            [('config_id', '=', config.id), ('stored_at', '!=', False), ('forwarded_at', '>=', hour_ago)],
            aggregates=['forward_legs:sum'])
        if (legs or 0) >= STORED_FORWARDS_PER_HOUR:
            return False
        self.write({'forward_legs': self.forward_legs + 1, 'forwarded_at': fields.Datetime.now(),
                    'forwarded_to': forward})
        return True

    def _take_stored(self, message=False):
        """Hand this call to its number's stored route, which answers every fetch for it from now on.

        A held or parked call is closed out of the history, since nobody here rang it, until the route takes a
        MESSAGE: then it is written to the history once, so the message can be heard. An open one stays open, so
        the look still learns when it ends and writes it to the history, with the time a stored dial and a message
        may take. A browser ring it was on ends, and its panels are told.
        """
        self.ensure_one()
        now = fields.Datetime.now()
        config = self.config_id
        values = {}
        if not self.stored_at:
            values['stored_at'] = now
        if self.ring_ref:
            self._leave_ring()
        if self.state == 'parked':
            values.update({'state': 'closed', 'ending': 'stored', 'ended_at': now, 'ledger_done': True})
        elif self.state == 'open':
            values['deadline'] = now + timedelta(
                seconds=config.ring_limit + 2 * config._talk_seconds() + DEADLINE_GRACE)
        if message and not self.voicemail:
            values['voicemail'] = True
            assignee = self.number_id.user_ids[:1]
            if not self.user_id and assignee:
                values['user_id'] = assignee.id
            if values.get('state', self.state) == 'closed':
                values['ledger_done'] = False
        if values:
            self.write(values)

    def _admit_parked(self, called, ending):
        """The client the next fetch of a parked call may use for one GET, or None.

        Only a first browser step with a step after it parks in a bounded room (`policy.ring_room`). When the
        look runs late, that room lets the caller go before the call is decided, and the carrier fetches again
        (`_park_again`). A park on the last step has no bound, so a second fetch for it is hung up on, and so
        is a fetch that says the call is ending.
        """
        self.ensure_one()
        config = self.config_id
        stages = self._stages()
        index = next_stage(stages)
        if (ending or self.number_id.e164 != called or index is None or index == len(stages) - 1
                or not config._line_ready() or not config._script_get_allowed()):
            return None
        try:
            return Client(*config._credentials(), budget=SCRIPT_GET_BUDGET), self.number_id.id, PARKED
        except Exception:
            return None

    def _park_again(self, raw):
        """A parked call's next fetch, after a GET: back to its room while the look decides the call.

        A GET that does not say the caller is there (held in the room, or live to the number) hangs up. A call
        the look rang since the fetch was admitted is answered as a ring's next fetch (`_ring_fetched`).
        """
        self.ensure_one()
        if self.state == 'open':
            return self._ring_fetched(raw)
        if not ringing_inbound(raw, self.sid, self.number_id.e164, self.room):
            return xml(), None
        return ring_room(self.room, CONFIRM_SECONDS), None

    def _admit_held(self, called, ending):
        """The client the next fetch of a held call may use for one GET, or None.

        A fetch that says the call is ending gets nothing: the row waits out its window and is refused. A fetch
        that comes in the grace after the window is answered: the last hold sent it, so its caller is there.
        """
        self.ensure_one()
        config = self.config_id
        if (ending or self.number_id.e164 != called or self._held_over()
                or not config._line_ready() or not config._script_get_allowed()):
            return None
        try:
            return Client(*config._credentials(), budget=SCRIPT_GET_BUDGET), self.number_id.id, HELD
        except Exception:
            return None

    def _held_over(self):
        """Whether this held call's window and the grace after it are over, so it is refused."""
        self.ensure_one()
        return self.deadline + timedelta(seconds=HELD_GRACE) <= fields.Datetime.now()

    def _admit_next(self, called, ending):
        """The same, for a fetch on a call that already rang: may it ask to move to the next step?

        Anyone holding the script address could say nobody answered, so this only ever costs
        one GET per try, and the GET still has to say the caller is there. A browser step's own
        fetch comes when its room lets the caller go (`policy.ring_room`) and says nothing of how
        the ring went: Connect's clock decides, once the GET says the caller is still there.
        """
        self.ensure_one()
        config = self.config_id
        if self.number_id.e164 != called:
            return None
        if self.ring_ref:
            return self._admit_ring_fetch(ending)
        if not falls_through(ending) or not config._dialing_on():
            return None
        rec = self._row(self.id)
        if (rec.stage_fetches >= STAGE_FETCHES
                or next_stage(rec._stages(), rec.stage) is None or not config._script_get_allowed()):
            return None
        rec.stage_fetches += 1
        try:
            return Client(*config._credentials(), budget=SCRIPT_GET_BUDGET), rec.number_id.id, rec.stage
        except Exception:
            return None

    def _admit_ring_fetch(self, ending):
        """The client a browser step's next fetch may use for one GET, or None.

        Only a step with another after it ends without a hangup, so only its fetch is expected. Once the
        ring is over, the fetches that may move it on count against STAGE_FETCHES like any other step's.
        """
        config = self.config_id
        rec = self._row(self.id)
        if ending or not rec._later_step() or not config._line_ready():
            return None
        if rec._unanswered_past_ring():
            if rec.stage_fetches >= STAGE_FETCHES:
                return None
            rec.stage_fetches += 1
        if not config._script_get_allowed():
            return None
        try:
            return Client(*config._credentials(), budget=SCRIPT_GET_BUDGET), rec.number_id.id, rec.stage
        except Exception:
            return None

    def _later_step(self):
        """Whether this call's route has a step after the one it is on, ringable now or not."""
        self.ensure_one()
        return self.stage < len(self.route or [ASSIGNED_PERSON]) - 1

    def _stages(self):
        """This call's steps as they can ring now. A row from before callflows has the one."""
        self.ensure_one()
        return self.number_id._inbound_stages(self.route or [ASSIGNED_PERSON])

    @api.model
    def _ring(self, config, number_id, sid, raw, after=None, failure=None):
        """With what the carrier said: the script for this call, and its row if it may ring.

        AFTER is HELD for a held call's next fetch, PARKED for a parked one's, or the step a fetch asked to
        move on from. FAILURE is how a held call's GET failed (`intent._get_failure`), and RAW is then None.
        Authority is read again, since the carrier was asked in between. The script is STORED when the number's
        stored route answers the fetch.
        """
        number = self.env['connect.apidaze.number'].sudo().browse(number_id).exists()
        if not number or number.config_id != config:
            return xml(), None
        # Two fetches for one call: the second waits here, then finds the first one's row.
        self.env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', [16828, config.id])
        # The lock a placed call's claim holds, since a forward uses up the same daily limit.
        self.env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', [16827, config.id])
        known = self.sudo().search([('sid', '=', sid), ('config_id', '=', config.id)], limit=1)
        if after == HELD:
            if not known or known.state != 'parked' or known.room:
                return xml(), None
            return self._row(known.id)._ring_held(raw, failure)
        if after == PARKED:
            if not known or known.state == 'closed' or not known.room:
                return xml(), None
            return self._row(known.id)._park_again(raw)
        # A fetch that lost the race to one that moved the call finds it on another step.
        if not known or known.state != 'open' or known.stage != after:
            return xml(), None
        rec = self._row(known.id)
        if rec.ring_ref:
            return rec._ring_fetched(raw)
        if not verified_inbound(raw, sid, number.e164) or not config._dialing_on():
            return xml(), None
        stages = rec._stages()
        index = next_stage(stages, after)
        if index is None:
            return xml(), None
        return rec._take_stage(stages, index), rec.id

    def _ring_held(self, raw, failure=None):
        """A held call's next fetch: ring its first step once the GET confirms it, hold it again, or hand it on.

        The fetch itself shows the carrier still has the caller, so only a GET that says otherwise refuses the
        row: one that answers the call is absent, or answers a call that is not this one. A GET that says the
        script has not reached the call yet (NOT_YET) holds the caller again while the window lasts. Past the
        window, and at once for a GET that gives no answer, the number's stored route answers (STORED). The
        first ring does not wait on calling being turned on.
        """
        self.ensure_one()
        if failure == ABSENT:
            self._refuse()
            return xml(), None
        if failure == NOT_YET and self.deadline > fields.Datetime.now() + timedelta(seconds=HOLD_SECONDS):
            return hold(), None
        if failure or raw is None:
            # Marked in the transaction that decides it, so a look cannot refuse the row before the route answers.
            self._take_stored()
            return STORED, None
        if not verified_inbound(raw, self.sid, self.number_id.e164):
            self._refuse()
            return xml(), None
        stages = self._stages()
        index = next_stage(stages)
        if not self.config_id._line_ready() or index is None:
            self._refuse()
            return xml(), None
        self.write({'state': 'open', 'caller': inbound_caller(raw)})
        return self._take_stage(stages, index), self.id

    def _ring_fetched(self, raw):
        """A browser step's next fetch, after its room let the caller go.

        Someone joined: the caller goes back to the room. The ring is still on (a person accepted late, or
        the carrier's clock ran ahead): back to the room for what is left of it. The ring is over and
        nobody joined: the next step, as for a dial nobody took, which waits on calling being turned on.
        """
        self.ensure_one()
        if not ringing_inbound(raw, self.sid, self.number_id.e164, self.room):
            return xml(), None
        if self.answered_user_id:
            return conference(self.room), None
        now = fields.Datetime.now()
        if not self._unanswered_past_ring():
            return ring_room(self.room, (self.ring_ends - now).total_seconds()), None
        stages = self._stages()
        index = next_stage(stages, self.stage)
        if index is None or not self.config_id._dialing_on():
            return xml(), None
        return self._take_stage(stages, index), self.id

    def _take_stage(self, stages, index):
        """Hold this call at one step, tell who it rings, and give the script for that step alone."""
        self.ensure_one()
        stage = stages[index]
        config = self.config_id
        now = fields.Datetime.now()
        ring, talk = ring_seconds(stage.ring, config.ring_limit), config._talk_seconds()
        values = {'stage': index, 'stage_fetches': 0, 'untrusted_ending': False,
                  'deadline': now + timedelta(seconds=ring + talk + DEADLINE_GRACE)}
        if self.ring_ref:
            self._leave_ring()
        if stage.people:
            values['rung_user_ids'] = [(4, user.id) for user in stage.people]
            if not self.user_id:
                values.update({'user_id': stage.people[:1].id, 'endpoint_id': stage.endpoint.id})
        if stage.forward:
            values.update({'forward_legs': self.forward_legs + 1, 'forwarded_at': now, 'forwarded_to': stage.forward})
        if stage.voicemail:
            assignee = self.number_id.user_ids[:1]
            if not self.user_id and assignee:
                values['user_id'] = assignee.id
            values['voicemail'] = True
            self.write(values)
            return voicemail_script(talk)
        if stage.browsers and not stage.phones:
            return self._ring_browsers(stage, values, ring, now, last=index >= len(stages) - 1)
        self.write(values)
        self._notify_ringing(stage.people)
        last = next_stage(stages, index) is None
        return inbound_step(self.number_id.e164, ring, talk, seats=() if stage.forward else stage.phones,
                            numbers=stage.phones if stage.forward else (), last=last)

    def _ring_browsers(self, stage, values, ring, now, last):
        """Park the caller in a private conference, and ring each person's browser.

        The caller's call keeps this row for as long as it rings. On the LAST step the script is the park,
        and a second fetch is hung up on, so only a person's join can bring anyone into the conference. A
        step with another after it holds the caller in the room for the ring alone (`policy.ring_room`), and
        the fetch that follows is answered by `_ring_fetched`. Only a turned-on browser seat reaches here:
        Number._seat_stage leaves the others out.
        """
        self.ensure_one()
        ends = now + timedelta(seconds=ring)
        # A parked caller is already in its room, so the room it was parked in is kept.
        self.write(dict(values, ring_ref=secrets.token_urlsafe(32), room=self.room or secrets.token_hex(16),
                        ring_ends=ends, ringing_user_ids=[(6, 0, stage.people.ids)]))
        self._notify_browser_ring(stage.people, ring)
        self._look_at(ends)
        return park(self.room) if last else ring_room(self.room, ring)

    def _leave_ring(self):
        """End a browser step, so the call can move on: the panels are told, and its room, reference, declines
        and unspent passes go with it. Only the stored route ends a step someone answered."""
        self.ensure_one()
        self._publish('ended', 'hung_up' if self.answered_user_id else 'declined' if self._everyone_declined()
                      else 'no_answer')
        self.join_ids.filtered(lambda join: not join.consumed_at).unlink()
        self.write({'ring_ref': False, 'ring_ends': False, 'room': False, 'declined_user_ids': [(5, 0, 0)],
                    'ringing_user_ids': [(5, 0, 0)]})

    def _look_at(self, when=None):
        """Have the look cron run at WHEN, or soon. It runs on the cron's own minute."""
        cron = self.env.ref('connect_apidaze.cron_poll_calls', raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger(when)

    def _caller_partner(self, user):
        """The contact USER's own access finds for the caller, as (id, name), or (False, '')."""
        self.ensure_one()
        if not self.caller:
            return False, ''
        try:
            partner = self.env['res.partner'].with_user(user).with_company(
                self.config_id.company_id).get_partner_by_number(self.caller)
            return partner.id or False, partner.name or ''
        except AccessError:
            return False, ''

    def _notify_browser_ring(self, people, ring):
        """Ring each person's browser on their own private channel, which is the only one that may hold a number."""
        self.ensure_one()
        for user in people or ():
            partner_id, name = self._caller_partner(user)
            user._bus_send('connect_apidaze_ring', {
                'call_ref': self.ring_ref, 'line_key': self.config_id._line_key(), 'from': self.caller or '',
                'caller_name': name, 'partner_id': partner_id, 'ring_seconds': ring})

    def _publish(self, state, reason_code, users=None):
        """Tell the panel how this ring stands. The message holds no number: anyone could listen for it."""
        self.ensure_one()
        if not self.ring_ref:
            return
        settings = self.env['connect.settings'].sudo()
        for user in users or self.ringing_user_ids:
            settings._notify_call_state(user.id, {
                'call_ref': self.ring_ref, 'line_key': self.config_id._line_key(),
                'state': state, 'reason_code': reason_code})

    def _everyone_declined(self):
        self.ensure_one()
        return bool(self.ringing_user_ids) and not (self.ringing_user_ids - self.declined_user_ids)

    def _answered_leg(self):
        """The answering browser's leg as (its call UUID, whether a read has found it), or (False, False).

        A call the stored route took has left the answerer's room, so their leg leaving says nothing of the caller.
        """
        self.ensure_one()
        if self.stored_at:
            return False, False
        join = self.join_ids.filtered(lambda row: row.consumed_at and row.user_id == self.answered_user_id)[:1]
        return (join.leg_sid, join.leg_seen) if join.leg_sid else (False, False)

    def _unanswered_past_ring(self):
        """Whether this call rang browsers, nobody joined, and the ring is over."""
        self.ensure_one()
        return bool(self.state == 'open' and self.ring_ref and not self.answered_user_id
                    and self.ring_ends and self.ring_ends <= fields.Datetime.now())

    def _outcome(self):
        """How a ring stands, as the panel's state and reason: still ringing, in the call, or how it ended."""
        self.ensure_one()
        if self.state == 'open':
            return ('in_call', 'answered') if self.answered_user_id else ('ringing', '')
        if self.answered_user_id:
            return 'ended', 'hung_up'
        if self._everyone_declined():
            return 'ended', 'declined'
        if self.ring_ends and self.ring_ends <= (self.ended_at or fields.Datetime.now()):
            return 'ended', 'no_answer'
        return 'ended', 'caller_left'

    def _joined(self, join, now):
        """Under a spent pass: the conference for its person's browser, or None. Authority is read again.

        The call, the seat and the person may all have changed since Accept, so the pass alone is not enough.
        """
        rec = self._row(self.id)
        user, config = join.user_id, rec.config_id
        seat = config._ringable_phone(user)
        # The ring is read on the clock after the lock is held: a look that found the ring over and
        # committed that before this ran is the one that ends the caller, so no join gets in behind it.
        if (rec.state != 'open' or not rec.ring_ref or rec.answered_user_id or config != join.config_id
                or not rec.ring_ends or rec.ring_ends <= fields.Datetime.now()
                or user not in rec.ringing_user_ids or user in rec.declined_user_ids
                or not config._line_ready() or not seat or seat.endpoint_type != 'browser'):
            return None
        # Talk is counted from the answer, not from when ringing began.
        rec.write({'answered_user_id': user.id, 'answered_at': now, 'user_id': user.id, 'endpoint_id': seat.id,
                   'deadline': now + timedelta(seconds=config._talk_seconds() + DEADLINE_GRACE)})
        seat._note_first_call(now)
        rec._publish('in_call', 'answered')
        return rec.room

    # What a person's panel asks of a ringing call. Each reads the person's authority again, and none says more
    # than "that call is no longer ringing for you" to someone it does not ring.
    @api.model
    def _rung(self, ring_ref):
        """The signed-in person and the locked row of the call they are rung for, or a refusal in words."""
        actor = self.env['connect.apidaze.intent']._actor()
        row = token(ring_ref) and self.sudo().search([('ring_ref', '=', ring_ref)], limit=1)
        if not row or actor.id not in row.ringing_user_ids.ids or row.company_id not in actor.company_ids:
            raise UserError(words.RING_GONE)
        return actor, self._row(row.id)

    @api.model
    def _answer(self, ring_ref):
        """A one-time pass for the person's browser to join the call, or a refusal. Nothing is joined yet."""
        def mint(env):
            actor, rec = env[self._name]._rung(ring_ref)
            if rec.state != 'open':
                raise UserError(words.RING_GONE)
            if rec.answered_user_id:
                raise UserError(words.ANSWERED_ELSEWHERE)
            config = rec.config_id
            seat = config._ringable_phone(actor)
            if (not rec.ring_ends or rec.ring_ends <= fields.Datetime.now() or actor.id in rec.declined_user_ids.ids
                    or not config._line_ready() or not seat or seat.endpoint_type != 'browser'):
                raise UserError(words.RING_GONE)
            plain = env['connect.apidaze.join']._mint(rec, actor)
            # The ring lasts as long as the pass does, so that a look at the end of the ring never ends
            # a caller whom a person has just accepted.
            ends = fields.Datetime.now() + timedelta(seconds=JOIN_SECONDS)
            if rec.ring_ends < ends:
                rec.ring_ends = ends
                rec._look_at(ends)
            return plain
        return self.env['connect.apidaze.intent']._transaction(mint)

    @api.model
    def _decline(self, ring_ref):
        """Record that this person declined. When everyone has, the ring ends now."""
        def work(env):
            actor, rec = env[self._name]._rung(ring_ref)
            if rec.state != 'open':
                raise UserError(words.RING_GONE)
            if rec.answered_user_id:
                raise UserError(words.ANSWERED_ELSEWHERE)
            rec.declined_user_ids = [(4, actor.id)]
            rec._publish('ended', 'declined', users=actor)
            if rec._everyone_declined():
                rec.ring_ends = fields.Datetime.now()
                rec._look_at()
        self.env['connect.apidaze.intent']._transaction(work)
        return True

    @api.model
    def _hang_up(self, ring_ref):
        """The answering person ends the call. Only the caller's leg, which Connect itself confirmed, is ended."""
        def plan(env):
            actor, rec = env[self._name]._rung(ring_ref)
            if rec.state != 'open':
                return None
            if not rec.answered_user_id:
                # Ended before the join: the pass a late fetch would spend is withdrawn.
                rec.join_ids.filtered(lambda join: join.user_id == actor and not join.consumed_at).unlink()
                return None
            if rec.answered_user_id.id != actor.id:
                raise UserError(words.RING_GONE)
            return rec.id, Client(*rec.config_id._credentials()), rec.sid
        found = self.env['connect.apidaze.intent']._transaction(plan)
        if found:
            rec_id, client, sid = found
            try:
                client.hangup(sid)
            except ProviderError:
                pass  # The look asks again until the carrier says the call is gone.
            self.env['connect.apidaze.intent']._transaction(lambda env: env[self._name]._row(rec_id)._look_at())
        return True

    @api.model
    def _poll(self, ring_ref):
        """Look at the carrier for this ring, at most every few seconds, and say how the ring stands now."""
        transaction = self.env['connect.apidaze.intent']._transaction

        def due(env):
            _actor, rec = env[self._name]._rung(ring_ref)
            now = fields.Datetime.now()
            if rec.state == 'open' and (not rec.looked_at or (now - rec.looked_at).total_seconds() >= LOOK_SECONDS):
                rec.looked_at = now
                return rec.id
            return None
        rec_id = transaction(due)
        if rec_id:
            self._look(rec_id)

        def stands(env):
            _actor, rec = env[self._name]._rung(ring_ref)
            state, reason = rec._outcome()
            return {'state': state, 'reason_code': reason}
        return transaction(stands)

    def _notify_ringing(self, people):
        """Tell each person on their own private channel, since this message holds the caller's number."""
        self.ensure_one()
        words = '%s, To %s' % (self.caller or UNKNOWN_CALLER, self.number_id.label or self.number_id.e164)
        for user in people or ():
            user._bus_send('simple_notification', {'type': 'info', 'title': RINGING, 'message': words})

    def _note_ending(self, ending):
        """Write down the first ending a fetch claims, and look at the call sooner because of it."""
        self.ensure_one()
        if not ending:
            return
        if not self.untrusted_ending:
            self.untrusted_ending = ending
        cron = self.env.ref('connect_apidaze.cron_poll_calls', raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    # The history
    def _close(self, ending):
        self.ensure_one()
        self.write({'state': 'closed', 'ending': ending, 'ended_at': self.ended_at or fields.Datetime.now()})

    def _emit(self):
        """Write this call to the history. Only a row the carrier confirmed exists to be written."""
        self.ensure_one()
        if self.ledger_done:
            return
        calls = self.env['connect.call'].sudo().with_context(connect_tool_id=self.tool_id.id)
        # A ring nobody answered has no length. An answered one counts from the answer. Any other counts from the ring.
        started = self.answered_at if self.ring_ref else self.create_date
        seconds = max(0, int(((self.ended_at or fields.Datetime.now()) - started).total_seconds())) if started else 0
        channel = self.env['connect.channel'].sudo().process_channel_event({
            'sid': self.sid, 'caller': self.caller or False, 'called': self.number_id.e164,
            'to': self.number_id.e164, 'called_pbx_user_id': self.user_id.connect_user.id,
            'status': 'in-progress', 'call_type': 'phone', 'technical_direction': 'inbound', 'duration': seconds,
        })
        channel.apidaze_inbound_id = self
        # The channel names who was called only when it is made, so the person who answered is written here.
        answerer = self.answered_user_id
        if answerer and channel.called_pbx_user != answerer.connect_user:
            channel.write({'called_pbx_user': answerer.connect_user.id, 'called_user': answerer.id})
        if not calls.process_call_event(channel):
            raise ValidationError('Core ledger did not accept the channel.')
        channel.call.apidaze_inbound_id = self
        if self.voicemail:
            channel.call._link_apidaze_voicemail(self)
        if self.rung_user_ids - channel.call.called_users:
            channel.call.called_users = [(4, user.id) for user in self.rung_user_ids]
        if self.state == 'closed':
            confirmed = self.ending == 'gone'
            if self.ring_ref and not self.answered_at:
                channel.status = 'no-answer'
                calls.process_call_event(channel)
            else:
                channel.status = 'completed' if confirmed else 'failed'
                calls.process_call_event(channel, None if confirmed else {
                    'error_code': 'unconfirmed',
                    'error_message': 'Connect closed this call without the carrier confirming how it ended.'})
            self.write({'ledger_done': True, 'ledger_waiting': False})

    @api.model
    def _emit_row(self, rec_id):
        """Write a call to the history. A failure hands it to the replay: the call is what matters."""
        try:
            self.env['connect.apidaze.intent']._transaction(lambda env: env[self._name]._row(rec_id)._emit())
        except Exception as exc:
            _logger.warning('APIdaze incoming call %s not written to the call ledger: %s', rec_id, type(exc).__name__)
            self._ledger_failed(rec_id)

    # What runs on its own. It never asks whether calling is on.
    @api.model
    def _row(self, rec_id):
        rec = self.sudo().browse(rec_id)
        self.env.cr.execute('SELECT id FROM connect_apidaze_inbound WHERE id=%s FOR UPDATE', [rec_id])
        rec.invalidate_recordset()
        return rec

    @api.model
    def _due(self, domain, needs_credentials=True):
        """The calls to look at in this run, oldest first. A copy leaves the carrier alone."""
        if self.env['ir.config_parameter'].sudo().get_param('database.is_neutralized'):
            return []
        rows = self.sudo().search(domain, order='id', limit=CRON_BATCH)
        if needs_credentials:
            saved = {config: config._credentials_saved() for config in rows.config_id}
            rows = rows.filtered(lambda rec: saved[rec.config_id])
        return rows.ids

    @api.model
    def _look(self, rec_id):
        """Ask the carrier whether a call is still there, and past its deadline ask it to end.

        No lock is held while the carrier answers. Only GETs that answer absent close it.
        """
        transaction = self.env['connect.apidaze.intent']._transaction

        def start(env):
            rec = env[self._name]._row(rec_id)
            if rec.state != 'open':
                return None
            return (Client(*rec.config_id._credentials()), rec.sid, list(rec.children or []),
                    rec.deadline < fields.Datetime.now(), bool(rec.ring_ref), rec._answered_leg())
        plan = transaction(start)
        if not plan:
            return
        client, sid, legs, late, rings, (leg, leg_seen) = plan
        try:
            legs, there = _still_there(client, sid, legs)
        except ProviderError:
            there = True
        # When an earlier read found the answering browser's own leg and it is now absent, that person
        # has gone without telling the server (a closed tab, a lost network), so the caller's leg is ended.
        # A leg no read ever found is never taken for one that left.
        found = left = False
        if there and leg:
            try:
                client.call(leg)
                found = True
            except ProviderError as exc:
                left = exc.code == 'absent' and leg_seen
        # A ring that ran out on the last step ends the caller's own call, the one a GET confirmed, and no
        # other leg. Someone may join in the moment between this read and the DELETE: that is why it is read again.
        def ring_over(env):
            rec = env[self._name]._row(rec_id)
            return rec._unanswered_past_ring(), rec._later_step()
        over, moves_on = transaction(ring_over) if there and rings else (False, False)
        # A step with another after it lets its caller go at the carrier, which then fetches the next step.
        if there and (late or (over and not moves_on) or left):
            for ended in (legs + [sid] if late else [sid]):
                try:
                    client.hangup(ended)
                except ProviderError:
                    pass  # The next look asks again.

        def record(env):
            rec = env[self._name]._row(rec_id)
            rec.children = legs
            if found and not leg_seen:
                rec.join_ids.filtered(lambda join: join.leg_sid == leg).write({'leg_seen': True})
            if rec.state == 'open' and not there:
                rec._close('gone')
                rec._publish(*rec._outcome())
                return True
            if over and rec._unanswered_past_ring():
                rec._publish('ended', 'declined' if rec._everyone_declined() else 'no_answer')
            return False
        if transaction(record):
            self._emit_row(rec_id)

    @api.model
    def _cron_look(self):
        """With the poller: notice calls that ended, end calls past their limits, write a closed call to the history."""
        each = self.env['connect.apidaze.intent']._each
        held_over = fields.Datetime.now() - timedelta(seconds=HELD_GRACE)
        each(self._due([('state', '=', 'parked'), ('room', '=', False), ('deadline', '<=', held_over)],
                       needs_credentials=False), self._refuse_held)
        self._confirm_parked(self._due([('state', '=', 'parked'), ('room', '!=', False)]))
        each(self._due([('state', '=', 'open')]), self._look)
        each(self._due([('state', '=', 'closed'), ('ledger_done', '=', False), ('ledger_waiting', '=', False),
                        ('ended_at', '>', fields.Datetime.now() - timedelta(hours=24))],
                       needs_credentials=False), self._emit_row)

    @api.model
    def _cron_watch(self):
        """With the watchdog: close what can no longer be confirmed. It asks the carrier nothing."""
        give_up = fields.Datetime.now() - timedelta(seconds=WATCHDOG_GRACE)
        intents = self.env['connect.apidaze.intent']

        def close(rec_id):
            def write(env):
                rec = env[self._name]._row(rec_id)
                if rec.state == 'parked':
                    rec._refuse()
                    return False
                if rec.state == 'open':
                    rec._close('unconfirmed')
                return True
            if not intents._transaction(write):
                return
            _logger.warning('APIdaze incoming call %s closed: the carrier never confirmed it ended', rec_id)
            self._emit_row(rec_id)
        intents._each(self._due([('state', 'in', ('parked', 'open')), ('deadline', '<', give_up)],
                                needs_credentials=False), close)
