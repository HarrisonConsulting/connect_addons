# -*- coding: utf-8 -*-
"""How the queue reads what a carrier says happened to a call.

A carrier's webhook checks the request, turns it into a CarrierEvent and hands
it to `connect.task.on_carrier_event`. Everything the queue decides about a
caller's life is decided here: who wins the call when an agent joins, when a
caller has abandoned, when a hold overflows or turns into a callback offer,
and how a failed callback counts. The carrier is then asked, through the seam,
to move its legs. An event that arrives twice finds the task already moved on
and changes nothing.
"""

import logging

from odoo import api, fields, models

from odoo.addons.connect.tools import carrier as neutral
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

from .queue import QUEUE_PROMPTS
from .task import HOLDING

_logger = logging.getLogger(__name__)

# How long a caller's own leg may sit outside the room after the queue moved
# it there (overflow, callback offer) before leaving the room reads as a hangup.
REDIRECT_GRACE_SECONDS = 180

# A caller who leaves this soon after an agent accepted did not talk to them.
NO_TALK_SECONDS = 15

# How long after their last failed move a silent caller is moved again without
# asking how to hold, and when one whose leg the carrier cannot read counts as
# gone.
UNMOVED_RETRY_SECONDS = 60
UNMOVED_LOST_SECONDS = 3600


class ConnectTask(models.Model):
    _inherit = 'connect.task'

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    @api.private
    @api.model
    def on_carrier_event(self, provider, event, task=None):
        """Apply `event` from `provider` to its task.

        `task` is given when the webhook's own address names the task.
        Returns a word for what changed, or False when nothing did.
        """
        if event.kind == 'supervisor_left':
            return self._on_supervisor_left(event)
        task = task or self._task_for_event(event)
        if not task:
            return False
        task = task.sudo()
        if event.kind in ('room_started', 'room_ended',
                          'participant_joined', 'participant_left'):
            return task._on_room_event(provider, event)
        if event.kind in ('caller_status', 'caller_left'):
            return task._on_caller_leg_status(event)
        if event.kind == 'callback_status':
            return task._on_callback_leg_status(event)
        if event.kind == 'amd_result':
            return task._on_callback_answered(event)
        return False

    @api.model
    def _task_for_event(self, event):
        Task = self.sudo()
        if event.room_name:
            return Task.search(
                [('conference_name', '=', event.room_name)], limit=1)
        if not event.leg_ref:
            return Task
        if event.kind in ('callback_status', 'amd_result'):
            return Task.search(
                [('outbound_call_sid', '=', event.leg_ref)], limit=1)
        # An agent can accept while the caller answers the callback offer.
        states = HOLDING + (
            ('assigned',) if event.kind == 'gather_result' else ())
        return Task.search([
            ('caller_sid', '=', event.leg_ref),
            ('state', 'in', states),
        ], limit=1)

    # ------------------------------------------------------------------
    # The room
    # ------------------------------------------------------------------

    def _agent_leg(self, leg_ref):
        """The agent dial leg `leg_ref`, or an empty recordset."""
        channel = self.env['connect.channel'].sudo().search(
            [('sid', '=', leg_ref)], limit=1) if leg_ref else None
        if channel and channel.is_queue_agent_dial:
            return channel
        return self.env['connect.channel']

    def _on_room_event(self, provider, event):
        self.ensure_one()
        # A caller who holds again enters a new room under the same name.
        if (event.room_ref and event.room_ref != self.conference_sid
                and (not self.conference_sid
                     or event.kind in ('room_started', 'participant_joined'))):
            self.write({'conference_sid': event.room_ref})
            _logger.info(
                '[supervisor] event=task_conference_sid_captured '
                'task_id=%s conference_sid=%s', self.id, event.room_ref)
        if event.kind == 'participant_joined' and event.leg_ref:
            if self._agent_leg(event.leg_ref):
                return self._on_agent_joined(
                    provider, event.leg_ref, event.room_ref)
            # The caller (or a supervisor) joined. A caller back in the
            # room ends the grace a deliberate move out of it bought.
            if self.caller_redirected_at:
                self.write({'caller_redirected_at': False})
            _logger.info(
                '[webhooks] event=caller_conference_join task_id=%s sid=%s',
                self.id, event.leg_ref)
            return 'joined'
        if event.kind in ('participant_left', 'room_ended'):
            return self._on_caller_exit(
                provider, event.leg_ref, event.kind == 'room_ended')
        return False

    def _on_agent_joined(self, provider, leg_ref, room_ref):
        """An agent's leg joined the room: the first to accept wins.

        ``reservation._accept()`` is one atomic claim on the task. The leg
        that makes it first wins the call and is made audible, and the
        winner's other endpoints stop ringing. Every later join (another
        agent under ring-all, or the winner's own second endpoint) finds the
        reservation no longer offered and is dropped from the room. The
        winning leg joining again, or its join delivered twice, stays.
        """
        self.ensure_one()
        channel = self._agent_leg(leg_ref)
        if not channel:
            return False
        Carrier = self.env['connect.carrier']
        res = channel.reservation_id
        won = False
        if res and res.state == 'offered':
            try:
                won = res._accept()
            except Exception as exc:
                # A concurrency conflict must replay the request rather than
                # demote the winning leg to a loser and drop it.
                reraise_if_concurrency_retry(exc)
                _logger.exception(
                    '[reservation] event=accept_on_join_failed '
                    'reservation_id=%s call_sid=%s', res.id, leg_ref)
                won = False
        if won:
            # The answered leg is the connected leg, so the close path acts
            # on its hangup only.
            if res.agent_call_sid != leg_ref:
                res.sudo().write({'agent_call_sid': leg_ref})
            try:
                Carrier._carrier_call(
                    'bridge_winner', provider, self, leg_ref, room_ref)
            except Exception:
                # Not replayed: the carrier was already asked to join the legs.
                _logger.exception(
                    '[reservation] event=bridge_winner_failed task_id=%s '
                    'sid=%s', self.id, leg_ref)
            try:
                res._cancel_dial_legs(except_sid=leg_ref)
            except Exception:
                # Not replayed: the carrier was already asked to join the legs.
                _logger.warning(
                    'Failed to cancel redundant legs for reservation %s',
                    res.id)
            return 'agent_won'
        winner = self.current_reservation_id
        if (self.state == 'assigned' and winner.state == 'accepted'
                and winner.agent_call_sid == leg_ref):
            return False
        try:
            Carrier._carrier_call(
                'drop_loser', provider, self, leg_ref, room_ref)
        except Exception:
            # Not replayed: the carrier was already asked to drop the leg.
            _logger.warning(
                '[reservation] event=drop_loser_failed task_id=%s sid=%s',
                self.id, leg_ref)
        return 'agent_dropped'

    def _on_caller_exit(self, provider, leg_ref, room_ended):
        """A leg left the room, or the room ended.

        - An agent's leg leaving is never an abandonment (a ring-all loser
          dropped, or a normal end after the bridge).
        - On a connected task the caller leaving, or the room ending,
          finishes the call by closing the accepted reservation. That close
          is idempotent, so this signal and the caller leg's own end
          signal never double-finish. A caller the queue moved out to answer
          the callback offer is on their way back to the agent who accepted
          meanwhile, so their leaving finishes nothing.
        - A holding caller leaving abandons, unless the queue moved the
          caller out of the room itself (`_caller_moved_out`).
        - Leaving can also show that an overflow move whose answer was lost
          took effect (`_finish_unconfirmed_overflow`).
        """
        self.ensure_one()
        if leg_ref and self._agent_leg(leg_ref):
            _logger.info(
                '[webhooks] event=agent_conference_leave task_id=%s sid=%s',
                self.id, leg_ref)
            return False
        if self.state == 'assigned':
            if room_ended or not leg_ref or leg_ref == self.caller_sid:
                moved_out = self._caller_moved_out(provider, leg_ref)
                if self._finish_unconfirmed_overflow(leg_live=moved_out):
                    return self.state
                if moved_out and not self.overflow_move_failed_at:
                    return False
                res = self.current_reservation_id
                if res and res.state == 'accepted':
                    try:
                        res._close('completed')
                    except Exception as exc:
                        reraise_if_concurrency_retry(exc)
                        _logger.exception(
                            '[webhooks] event=conference_exit_finalize_failed '
                            'task_id=%s sid=%s', self.id, leg_ref)
                    else:
                        _logger.info(
                            '[webhooks] event=conference_exit_finalized '
                            'task_id=%s sid=%s', self.id, leg_ref)
                        return 'finished'
            return False
        if self.state not in HOLDING:
            return False
        if self._caller_moved_out(provider, leg_ref):
            if self._finish_unconfirmed_overflow(leg_live=True):
                return self.state
            _logger.info(
                '[webhooks] event=caller_exit_redirect_ignored '
                'task_id=%s room_ended=%s', self.id, room_ended)
            return False
        return self._abandon_while_holding('caller_left_conference') and self.state

    def _caller_moved_out(self, provider, leg_ref):
        """True when the caller is outside the room because the queue moved
        them there within the grace, and their leg is still live."""
        self.ensure_one()
        if not self.caller_redirected_at:
            return False
        age = (fields.Datetime.now() - self.caller_redirected_at).total_seconds()
        return age < REDIRECT_GRACE_SECONDS and not self._caller_leg_ended(
            provider, leg_ref or self.caller_sid)

    def _caller_leg_ended(self, provider, leg_ref, unreadable=True):
        """True when the carrier says leg `leg_ref` is gone.

        `unreadable` is the answer when the carrier cannot say. By default
        that reads as gone: a stranded holding task is worse than a rare
        abandonment of a caller who was only being moved.
        """
        if not leg_ref:
            return True
        try:
            outcome = self.env['connect.carrier']._carrier_call(
                'leg_state', provider, leg_ref)
        except Exception:
            # Not replayed: this only reads the leg at the carrier.
            _logger.exception(
                '[webhooks] event=caller_leg_fetch_failed sid=%s', leg_ref)
            return unreadable
        return outcome in neutral.ENDED

    # ------------------------------------------------------------------
    # The caller's own leg
    # ------------------------------------------------------------------

    def _on_caller_leg_status(self, event):
        """The caller's leg ended while holding: an abandonment."""
        self.ensure_one()
        if event.kind != 'caller_left' and not event.ended:
            return False
        return self._abandon_while_holding('caller_leg_ended') and self.state

    def _fail_holding(self, reason):
        """The carrier could not keep the caller holding."""
        self.ensure_one()
        if self.state not in HOLDING:
            return False
        self.write({'state': 'failed', 'ended_at': fields.Datetime.now()})
        _logger.info(
            '[webhooks] event=holding_failed task_id=%s reason=%s',
            self.id, reason)
        return 'failed'

    # ------------------------------------------------------------------
    # Holding: overflow and the callback offer
    # ------------------------------------------------------------------

    def _held_since(self):
        """When the caller's current hold began: the original entry, or the
        PIN redemption that started a rejoined caller's hold."""
        self.ensure_one()
        return self.callback_pin_redeemed_at if self.is_bridge else self.entered_at

    def _overflow(self, provider=None):
        """Give the holding caller the queue's overflow treatment.

        `provider` is the carrier the caller is on when the request names it;
        otherwise the task says.

        The caller's leg is moved out of the room first, and only a move the
        carrier confirms ends the hold: an agent leg can end the room as it
        leaves, so withdrawing the offers of a caller still in it would hang
        up on them. After any other answer the task keeps holding with its
        offers open, and an agent who joins wins the caller. The caller's
        next hold request, which only a caller still in the room makes,
        moves them again, and so does the sweep for a caller whose request
        was lost (`_recover_unmoved_caller`). When the carrier's answer is
        unknown the move may have taken effect, which the caller leaving
        shows (`_finish_unconfirmed_overflow`).

        True when the caller was moved. A caller an agent has already
        accepted stays with that agent.
        """
        self.ensure_one()
        if not self._claim_holding():
            return False
        try:
            moved = self.env['connect.carrier']._carrier_call(
                'redirect_leg', provider or self._carrier_provider(), self, 'overflow',
                self.queue_id.sudo()._redirect_program(self, 'overflow'))
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[queue] event=overflow_move_failed task_id=%s', self.id)
            moved = False
        if not moved:
            unknown = moved is None or self.overflow_move_unknown
            vals = {
                'overflow_move_failed_at': fields.Datetime.now(),
                'overflow_move_unknown': unknown,
            }
            if not unknown:
                vals['caller_redirected_at'] = False
            self.write(vals)
            return False
        self._end_overflowed()
        return True

    def _finish_unconfirmed_overflow(self, leg_live):
        """The caller left the room: end the hold as overflowed when that
        shows an overflow move of unknown outcome took effect.

        True when it did. A live leg is on the overflow program. One that has
        ended may have heard that program out, which only matters to a queue
        that promises a callback in it. An agent who accepted has been alone
        in the room and is let go, unless they had time to talk: that caller
        was served, even while the carrier still reports their leg as live.
        """
        self.ensure_one()
        now = fields.Datetime.now()
        if (not self.overflow_move_unknown or not self.caller_redirected_at
                or (now - self.caller_redirected_at).total_seconds()
                >= REDIRECT_GRACE_SECONDS):
            return False
        if not leg_live and self.queue_id.overflow_action != 'callback':
            return False
        if (self.state == 'assigned' and self.assigned_at
                and (now - self.assigned_at).total_seconds() >= NO_TALK_SECONDS):
            return False
        if not self._claim_holding() and self.state != 'assigned':
            return False
        self._end_overflowed()
        return True

    def _recover_unmoved_caller(self):
        """Look after a holding caller whose overflow move failed and who has
        not asked how to hold since: abandon one whose leg is gone, and move
        one who is still on the line again."""
        self.ensure_one()
        ended = self._caller_leg_ended(
            self._carrier_provider(), self.caller_sid, unreadable=None)
        if ended is None:
            age = fields.Datetime.now() - self.overflow_move_failed_at
            if age.total_seconds() < UNMOVED_LOST_SECONDS:
                return
            ended = True
        if ended:
            self._abandon_while_holding('unmoved_caller_gone')
        else:
            self._overflow()

    def _end_overflowed(self):
        """End the hold of a caller who left the room for the overflow.

        The task ends as timed out and its open offers are withdrawn;
        `callback` also mints a PIN the caller redeems to rejoin at the saved
        position. An agent who accepted an empty room is withdrawn like the
        others. The caller must be claimed (`_claim_holding`).
        """
        self.ensure_one()
        queue = self.queue_id
        callback = queue.overflow_action == 'callback'
        if callback:
            self._mint_callback_pin(self.caller_number)
        self.write({
            'state': 'timed_out',
            'ended_at': fields.Datetime.now(),
            'overflow_move_failed_at': False,
            'overflow_move_unknown': False,
            'assigned_at': False,
            'assigned_agent_id': False,
        })
        _logger.info(
            'Task %s overflow handled: action=%s, wait=%ss',
            self.id, queue.overflow_action, queue.max_wait_time)
        self._revoke_open_reservations()
        if callback:
            self._deliver_callback_pin()

    @api.private
    @api.model
    def rejoin_by_pin(self, pin, caller_number, leg_ref=None):
        """Redeem `pin` for the caller on `leg_ref` and offer the task again.

        Returns what `verify_pin_and_rejoin` returns: the task, 'expired' or
        False.
        """
        self = self.sudo()
        result = self.verify_pin_and_rejoin(pin, caller_number, call_sid=leg_ref)
        if isinstance(result, models.BaseModel) and result:
            try:
                self.env['connect.dispatcher'].dispatch_task(result)
            except Exception as exc:
                reraise_if_concurrency_retry(exc)
                _logger.exception(
                    'Bridge wiring failed for task %s', result.id)
        return result

    # ------------------------------------------------------------------
    # A callback placed to the caller
    # ------------------------------------------------------------------

    def _on_callback_leg_status(self, event):
        self.ensure_one()
        if event.outcome not in ('no_answer', 'busy', 'failed', 'canceled'):
            return False
        return self._count_failed_callback()

    def _on_callback_answered(self, event):
        """A machine answering is a failed attempt; a person, or a carrier
        that cannot tell, is connected."""
        self.ensure_one()
        if event.answered_by == 'machine':
            return self._count_failed_callback()
        try:
            self.env['connect.dispatcher'].dispatch_task(self)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                'Failed to redispatch task %s after AMD result', self.id)
        return 'dispatched'

    def _count_failed_callback(self):
        self.ensure_one()
        attempts = (self.callback_attempts or 0) + 1
        max_attempts = self.queue_id.retry_callback_max_attempts or 0
        if max_attempts and attempts >= max_attempts:
            self.write({
                'state': 'failed',
                'callback_attempts': attempts,
                'ended_at': fields.Datetime.now(),
            })
            return 'failed'
        self.write({'callback_attempts': attempts})
        return 'retry'

    # ------------------------------------------------------------------
    # Supervisors
    # ------------------------------------------------------------------

    @api.model
    def _on_supervisor_left(self, event):
        """A supervisor's leg ended: close the audit row and make the
        supervisor Ready again."""
        if not event.leg_ref or not event.ended:
            return False
        audit = self.env['connect.supervisor.audit'].sudo().close_open_audit(
            event.leg_ref)
        if not audit:
            return False
        ready = self.env.ref('connect.activity_ready', raise_if_not_found=False)
        if ready:
            try:
                audit.supervisor_id.set_activity(ready.id)
            except Exception as exc:
                reraise_if_concurrency_retry(exc)
                _logger.exception(
                    '[supervisor] event=supervisor_ready_restore_failed '
                    'audit_id=%s supervisor_id=%s',
                    audit.id, audit.supervisor_id.id)
        return 'audit_closed'


class ConnectQueue(models.Model):
    _inherit = 'connect.queue'

    @api.private
    def on_hold(self, provider, task, params=None):
        """The program for a caller holding in this queue's room.

        Each time the carrier asks how the hold goes on, the queue decides
        whether the caller overflows, is offered a callback once, or keeps
        holding. The carrier moves the leg onto the queue's program for the
        first two and adapts the hold program for all three.
        """
        self.ensure_one()
        Carrier = self.env['connect.carrier']
        decision = self._hold_decision(task)
        if (decision == 'callback_offer'
                and not Carrier.carrier_capabilities(provider).get('originate_callback')):
            _logger.info(
                '[queue] event=callback_offer_skipped task_id=%s queue_id=%s '
                'provider=%s', task.id, self.id, provider)
            # The carrier cannot call back, so the offer is spent here and
            # the next hold request does not decide it again.
            task.sudo().write({'callback_offer_eligible': False})
            decision = 'hold'
        if decision == 'callback_offer' and not task._claim_holding():
            decision = 'hold'
        if decision == 'overflow':
            if task.overflow_move_unknown:
                # They ask from inside the room, so no earlier move took effect.
                task.overflow_move_unknown = False
            task._overflow(provider)
        elif decision == 'callback_offer':
            # Clear the flag before moving the caller, so the next hold
            # request does not offer again.
            task.sudo().write({'callback_offer_eligible': False})
            Carrier._carrier_call(
                'redirect_leg', provider, task, 'callback_offer',
                self._redirect_program(task, 'callback_offer'))
        return Carrier._carrier_call(
            'hold_loop', provider, task, decision,
            self._hold_program(task, decision), params or {})

    def _hold_program(self, task, decision):
        """The program a caller holding in the room hears once the queue
        decided `decision`; it ends by asking for the same document again.

        A caller being moved out hears a short pause while the move lands,
        then asks again, so a move that failed is made again.
        A rejoined caller holds in the bridge room on the bridge hold audio.
        """
        self.ensure_one()
        if decision != 'hold':
            return (neutral.Pause(5), neutral.Redirect())
        if task.is_bridge:
            url = self._audio_url(
                self._prompt_audio('bridge_hold_audio_id'), task)
            if url:
                return (neutral.Play(url), neutral.Redirect())
            return (neutral.Pause(60), neutral.Redirect())
        program = []
        if task.entered_at:
            position = self.env['connect.task'].sudo().search_count([
                ('queue_id', '=', self.id),
                ('state', '=', 'pending'),
                ('entered_at', '<', task.entered_at),
            ]) + 1
            if position > 1:
                program.append(self._queue_prompt(
                    'position', {'position': position, 'task': task}))
            else:
                program.append(self._queue_prompt('next_in_line'))
        url = self._wait_music_url(task)
        program.append(neutral.Play(url) if url else neutral.Pause(20))
        program.append(neutral.Redirect())
        return tuple(verb for verb in program if verb)

    def _wait_music_url(self, task):
        """The wait music a holding caller hears: the queue's own, else the
        default hold music, else None for silence."""
        self.ensure_one()
        url = self._audio_url(self._prompt_audio('wait_music_audio_id'), task)
        if url:
            return url
        return self.env['connect.settings'].sudo().get_param(
            'default_hold_music_url') or None

    def _audio_url(self, audio, task):
        """The play URL of `audio` for `task`, or None when it has none or
        cannot be rendered."""
        if not audio:
            return None
        try:
            return audio.get_play_url(record=task) or None
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.exception(
                '[queue] event=hold_audio_failed queue_id=%s audio_id=%s',
                self.id, audio.id)
            return None

    def _redirect_program(self, task, purpose):
        """The program a caller moved out of the room runs for `purpose`:
        'overflow' (the queue's overflow treatment) or 'callback_offer'
        (press 1 for a callback, else back into the room)."""
        self.ensure_one()
        if purpose == 'overflow':
            if self.overflow_action == 'voicemail':
                return (
                    self._prompt_verb(
                        'overflow_audio_id', QUEUE_PROMPTS['overflow_voicemail'],
                        None, task),
                    neutral.Record(event='voicemail', max_seconds=120),
                )
            if self.overflow_action == 'callback':
                return (
                    self._prompt_verb(
                        'overflow_audio_id', QUEUE_PROMPTS['overflow_callback'],
                        None, task),
                    self._prompt_verb(
                        'overflow_callback_audio_id',
                        QUEUE_PROMPTS['callback_pin_saved'],
                        'audio_callback_pin_saved', task),
                    neutral.Hangup(),
                )
            return (
                self._prompt_verb(
                    'overflow_audio_id', QUEUE_PROMPTS['overflow_hangup'],
                    None, task),
                neutral.Hangup(),
            )
        if purpose == 'callback_offer':
            return (
                neutral.Gather(
                    event='callback_choice:%d' % self.id, digits=1, timeout=5,
                    prompts=(self._prompt_verb(
                        'callback_offer_audio_id',
                        QUEUE_PROMPTS['callback_offer'], None, task),)),
                neutral.Park(
                    room=task._ensure_conference_name(),
                    wait_event='hold:%d' % self.id, end_on_exit=True),
            )
        raise ValueError('Unknown redirect purpose: %s' % purpose)

    def _prompt_verb(self, field_name, literal, seed, task):
        """The verb that speaks a prompt: the queue's `field_name` audio,
        else the prompt seeded as `seed`, else `literal`. Without an audio
        library the literal is spoken."""
        return neutral.Say(literal)

    @api.private
    def on_callback_choice(self, provider, task, digits):
        """The program after the caller moved out by the callback offer
        pressed `digits`.

        '1' takes the callback: the PIN is minted and delivered on a call
        placed back to the caller, who hears the confirmation and is hung
        up on. Anything else, or an agent who accepted meanwhile, returns
        the caller to the room.
        """
        self.ensure_one()
        if (digits or '').strip() != '1' or not task.request_callback():
            return (neutral.Park(
                room=task._ensure_conference_name(),
                wait_event='hold:%d' % self.id, end_on_exit=True),)
        _logger.info(
            '[queue] event=callback_requested task_id=%s queue_id=%s '
            'provider=%s', task.id, self.id, provider)
        if self.callback_mode == 'pin_rejoin':
            confirm = self._prompt_verb(
                'callback_pin_saved_audio_id', QUEUE_PROMPTS['callback_pin_saved'],
                'audio_callback_pin_saved', task)
        else:
            confirm = self._prompt_verb(
                'callback_saved_audio_id', QUEUE_PROMPTS['callback_saved'],
                'audio_callback_saved', task)
        return (confirm, neutral.Hangup())

    def _hold_decision(self, task):
        """'overflow', 'callback_offer' or 'hold' for `task` right now.

        A caller whose overflow move failed asks from inside the room, so
        they still need it. One already moved is on their way out: the
        answer stays 'overflow', which `_overflow` does not repeat for a
        task that has ended.
        """
        self.ensure_one()
        holding = task.state in HOLDING
        if task.state == 'timed_out' or holding and task.overflow_move_failed_at:
            return 'overflow'
        held_since = task._held_since()
        if (self.max_wait_time and self.max_wait_time > 0 and held_since
                and holding):
            held = (fields.Datetime.now() - held_since).total_seconds()
            if held >= self.max_wait_time:
                _logger.info(
                    '[queue] event=conference_overflow task_id=%s queue_id=%s '
                    'wait=%ss max=%ss', task.id, self.id, int(held),
                    self.max_wait_time)
                return 'overflow'
        if (holding and not task.is_bridge and task.callback_offer_eligible
                and self._prompt_audio('callback_offer_audio_id')):
            _logger.info(
                '[queue] event=conference_callback_offer task_id=%s '
                'queue_id=%s', task.id, self.id)
            return 'callback_offer'
        return 'hold'

    @api.model
    def _rejoin_queue(self, caller_number):
        """The queue a caller whose PIN failed may rejoin: the queue of
        their latest callback, else the first queue."""
        if caller_number:
            recent = self.env['connect.task'].sudo().search([
                ('callback_number', '=', caller_number),
            ], order='entered_at desc', limit=1)
            if recent and recent.queue_id:
                return recent.queue_id
        return self.sudo().search([], limit=1)
