# -*- coding: utf-8 -*-

import logging
from odoo import fields
from odoo.http import request, Controller, route
from odoo.addons.connect_enqueue.models.log_utils import sanitize_payload
from odoo.addons.connect_pbx.tools import reraise_if_concurrency_retry

logger = logging.getLogger(__name__)


class QueueWebhookController(Controller):
    """Webhook handlers for queue operations"""

    @staticmethod
    def check_signature(data):
        """Verify Twilio request signature"""
        settings = request.env['connect.settings'].sudo()
        return settings._validate_twilio_request(request.httprequest, data)

    @staticmethod
    def _webhook_env():
        """Return the env scoped to the webhook user — same pattern other
        endpoints use. Centralised so all bridge handlers stay consistent.

        ``with_user`` is a recordset method, NOT an Environment method —
        calling it on ``request.env`` raises AttributeError and silently
        kills every handler that routes through here. Environment.__call__
        (cr, user, context, su) is the correct re-scoping primitive.
        """
        return request.env(
            user=request.env.ref('connect.user_connect_webhook').id)

    @route('/twilio/webhook/queue/<int:q_id>/on_action', methods=['POST'], type='http', auth='public', csrf=False)
    def queue_on_action(self, q_id, **kw):
        """
        Called when caller leaves the queue (by Twilio).
        This is where we detect if caller hung up (abandoned).
        """
        if not self.check_signature(kw):
            return '<Response><Say>Invalid Twilio request!</Say></Response>'
        try:
            queue = request.env['connect.queue'].with_user(request.env.ref("connect.user_connect_webhook"))
            res = queue.on_action(q_id, kw)
            return f'{res}'
        except Exception as exc:
            # These http routes dispatch under service.model.retrying
            # (odoo/http.py rw path), so a transient concurrency error must
            # propagate to be replayed — swallowing it drops the abandon
            # signal AND leaves the transaction aborted (see connect_pbx.tools.reraise_if_concurrency_retry).
            reraise_if_concurrency_retry(exc)
            logger.exception('queue_on_action failed for queue=%s CallSid=%s', q_id, kw.get('CallSid'))
            return '<Response><Hangup/></Response>'

    @route('/twilio/webhook/queue/<int:q_id>/render_wait_app', methods=['POST'], type='http', auth='public', csrf=False)
    def queue_render_wait(self, q_id, **kw):
        """
        Called when caller enters queue or periodically while waiting.
        """
        if not self.check_signature(kw):
            return '<Response><Say>Invalid Twilio request!</Say></Response>'
        try:
            queue = request.env['connect.queue'].with_user(request.env.ref("connect.user_connect_webhook"))
            res = queue.render_wait_app(q_id, kw)
            return f'{res}'
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('queue_render_wait failed for queue=%s CallSid=%s', q_id, kw.get('CallSid'))
            # Defensive path (something already failed). Try the seeded global
            # prompt, but keep a hard literal fallback in case the DB/audio
            # lookup is itself the failure.
            try:
                return self._global_prompt_response(
                    self._webhook_env(),
                    'connect_enqueue.audio_sys_please_hold',
                    'Please hold.', pause=10)
            except Exception as exc2:
                reraise_if_concurrency_retry(exc2)
                return '<Response><Say>Please hold.</Say><Pause length="10"/></Response>'

    @route('/twilio/webhook/queue/caller_status', methods=['POST'], type='http', auth='public', csrf=False)
    def queue_caller_status(self, **kw):
        """
        Status callback for the caller's call.
        This is how we detect when callers hang up.
        """
        if not self.check_signature(kw):
            return False
        try:
            caller_sid = kw.get('CallSid')
            call_status = kw.get('CallStatus')

            logger.info(f'Caller status update: {caller_sid} -> {call_status}')

            # The abandon path writes the connect.task surface directly.
            task = request.env['connect.task'].with_user(
                request.env.ref('connect.user_connect_webhook')
            ).sudo().search([
                ('caller_sid', '=', caller_sid),
                ('state', 'in', ('pending', 'offered')),
            ], limit=1)

            if task and call_status in (
                    'completed', 'failed', 'busy', 'no-answer', 'canceled'):
                task.write({
                    'state': 'abandoned',
                    'ended_at': fields.Datetime.now(),
                    'abandoned_at': fields.Datetime.now(),
                })
                logger.info(
                    'Task %s abandoned - caller status: %s',
                    task.id, call_status)

            return ''
        except Exception as exc:
            # A serialization failure here (two abandon signals racing the same
            # task row) must propagate so Odoo's HTTP dispatcher retries the
            # request, not be swallowed into a 200 that drops the abandon.
            reraise_if_concurrency_retry(exc)
            logger.exception('queue_caller_status failed for CallSid=%s', kw.get('CallSid'))
            return ''

    @route('/twilio/webhook/queue/request_callback', methods=['POST'], type='http', auth='public', csrf=False)
    def queue_request_callback(self, **kw):
        """Called when caller presses option to request callback.

        connect.task is the single source of truth.
        """
        if not self.check_signature(kw):
            return '<Response><Say>Invalid Twilio request!</Say></Response>'

        caller_sid = kw.get('CallSid')
        caller_number = kw.get('From')
        env = self._webhook_env()

        task = env['connect.task'].sudo().search([
            ('caller_sid', '=', caller_sid),
            ('state', 'in', ('pending', 'offered')),
        ], limit=1)

        if not task:
            # Don't leak full PSTN number — log a redacted hash digest.
            logger.warning(
                'No queue task found for callback request from %s',
                sanitize_payload({'caller_number': caller_number}).get(
                    'caller_number'))
            return self._global_prompt_response(
                env, 'connect_enqueue.audio_sys_no_queue_entry',
                'Sorry, we could not find your queue entry.', hangup=True)

        try:
            from twilio.twiml.voice_response import VoiceResponse
            task.request_callback(caller_number)
            callback_mode = task.queue_id.callback_mode
            voice = VoiceResponse()
            if callback_mode == 'pin_rejoin':
                self._play_prompt(
                    voice, task.queue_id.callback_pin_saved_audio_id, task,
                    'Your position in the queue has been saved. We will send '
                    'you a message with your P. I. N. Call back and enter your '
                    'P. I. N. to rejoin at your saved position. Thank you.',
                    env=env,
                    seed_xmlid='connect_enqueue.audio_callback_pin_saved')
            else:
                # direct_connect mode
                self._play_prompt(
                    voice, task.queue_id.callback_saved_audio_id, task,
                    'Your position in the queue has been saved. We will call '
                    'you back when an agent is available. Thank you.',
                    env=env,
                    seed_xmlid='connect_enqueue.audio_callback_saved')
            voice.hangup()
            logger.info('Callback requested for task %s', task.id)
            return str(voice)
        except Exception as exc:
            # A concurrency conflict on the callback writes must be replayed
            # by service.model.retrying, not converted into a "sorry, there
            # was an error" prompt with the callback state silently lost.
            reraise_if_concurrency_retry(exc)
            logger.exception('Error requesting callback')
            return self._global_prompt_response(
                env, 'connect_enqueue.audio_sys_callback_error',
                'Sorry, there was an error processing your callback request.',
                hangup=True)

    # NOTE: PIN minting + delivery live on connect.task
    # (request_callback / _mint_callback_pin / _deliver_callback_pin) so the
    # callback overflow action in models/queue.py shares the exact same
    # path — the controller-local _task_request_callback they replaced never
    # stamped callback_pin_expires_at, so every PIN read as expired (A-01).

    @route('/twilio/webhook/queue/verify_pin', methods=['POST'], type='http', auth='public', csrf=False)
    def queue_verify_pin(self, **kw):
        """
        Called when caller dials back and enters PIN to rejoin queue.
        Expects 'Digits' parameter with the PIN entered.

        On valid + unredeemed + within-TTL PIN, the entry is moved to
        bridge_waiting and the caller is parked in a per-entry conference.
        Dispatch via _dispatch_bridge_entry begins immediately. The TwiML
        returned to Twilio holds the caller in the conference until an
        agent participant joins (muted) and is unmuted via bridge_status.
        """
        if not self.check_signature(kw):
            return '<Response><Say>Invalid Twilio request!</Say></Response>'

        pin = kw.get('Digits', '')
        caller_number = kw.get('From')
        env = self._webhook_env()

        if not pin:
            # First call: gather PIN. Timeout falls through to a Gather
            # offering rejoin (don't cut the caller off — let them retry or
            # rejoin the main queue).
            return self._twiml_gather_pin(env, caller_number)

        # connect.task is the only PIN-verify surface. The CallSid is
        # passed through so the rejoin reset repoints the task's
        # leg-of-record to the redeemer leg atomically with redemption.
        result = env['connect.task'].verify_pin_and_rejoin(
            pin, caller_number, call_sid=kw.get('CallSid'))

        if result is False:
            return self._twiml_invalid_pin(env, caller_number)

        if result == 'expired':
            holder = env['connect.task'].sudo().search([
                ('callback_pin', '=', pin),
                ('callback_number', '=', caller_number),
            ], limit=1)
            queue = holder.queue_id if holder else env['connect.queue']
            return self._twiml_expired_pin(queue, holder)

        # Valid PIN — `result` is the matching connect.task record, already
        # reset (state=pending, hunt state cleared, caller_sid repointed to
        # this leg) by verify_pin_and_rejoin.
        holder = result
        try:
            # Task path: re-dispatch picks up is_bridge=True.
            env['connect.dispatcher'].dispatch_task(holder)
        except Exception as exc:
            # dispatch_task takes agent advisory locks + task row locks; a
            # deadlock/serialization conflict here must be replayed, not
            # parked as a never-dispatched bridge task.
            reraise_if_concurrency_retry(exc)
            logger.exception(
                'Bridge wiring failed for task %s', holder.id)

        return self._twiml_bridge_entry(holder)

    # ------------------------------------------------------------------
    # Bridge conference lifecycle routes
    # ------------------------------------------------------------------

    @route('/twilio/webhook/queue/bridge_wait/<int:entry_id>',
           methods=['POST'], type='http', auth='public', csrf=False)
    def bridge_wait(self, entry_id, **kw):
        """waitUrl handler for the bridge (PIN-rejoin) conference.

        Plays the hold audio ONCE per request and ``<Redirect/>``s so
        Twilio re-requests this URL each iteration — the re-poll that
        carries the max-wait ceiling below, mirroring the standard path's
        ``_render_conference_wait`` loop. (Formerly ``loop="0"``, which
        bought zero per-iteration webhook cost at the price of NO exit:
        with nothing re-evaluating the hold, a rejoined caller no agent
        was ever dialed for sat in an empty conference forever.)

        The ceiling is queue.max_wait_time — the same one the standard
        conference wait enforces — but measured from
        ``callback_pin_redeemed_at``, the start of THIS hold: entered_at
        is the immutable original entry and may already be past the
        ceiling the moment the PIN is redeemed. The state guard mirrors
        the standard path: never push a second overflow after one fired.

        B2 (1.7.1): the URL still uses ``entry_id`` for backwards-compat
        with in-flight Twilio webhook URLs; the lookup target is now
        ``connect.task``.
        """
        if not self.check_signature(kw):
            return '<Response><Say>Invalid Twilio request!</Say></Response>'
        try:
            env = self._webhook_env()
            task = env['connect.task'].sudo().browse(entry_id).exists()
            if not task:
                return '<Response><Hangup/></Response>'
            queue = task.queue_id
            if (queue.max_wait_time and queue.max_wait_time > 0
                    and task.callback_pin_redeemed_at
                    and task.state in ('pending', 'offered')):
                held = (fields.Datetime.now()
                        - task.callback_pin_redeemed_at).total_seconds()
                if held >= queue.max_wait_time:
                    logger.info(
                        '[webhooks] event=bridge_overflow task_id=%s '
                        'queue_id=%s held=%ss max=%ss', task.id, queue.id,
                        int(held), queue.max_wait_time)
                    # Overflow needs <Hangup>/<Record> verbs a conference
                    # waitUrl cannot host — REST-redirect the caller leg
                    # out, exactly like the standard path.
                    overflow_twiml = queue._handle_queue_overflow(task)
                    queue._push_twiml_to_call(
                        task.caller_sid, overflow_twiml, task)
                    return ('<?xml version="1.0" encoding="UTF-8"?>'
                            '<Response><Pause length="5"/></Response>')
            audio = queue.bridge_hold_audio_id
            url = audio.get_play_url(record=task) if audio else None
            if url:
                return (f'<?xml version="1.0" encoding="UTF-8"?>'
                        f'<Response><Play>{url}</Play>'
                        f'<Redirect/></Response>')
            return ('<?xml version="1.0" encoding="UTF-8"?>'
                    '<Response><Pause length="60"/><Redirect/></Response>')
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('bridge_wait failed entry_id=%s', entry_id)
            return '<Response><Pause length="30"/></Response>'

    @route('/twilio/webhook/queue/bridge_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def bridge_status(self, **kw):
        """Conference statusCallback. On agent participant-join, run the
        date_created tiebreak: earliest participant wins (unmuted), all
        others kicked. On caller leave / conference end, mark abandoned.
        """
        if not self.check_signature(kw):
            return ''
        try:
            event = kw.get('StatusCallbackEvent', '')
            conference_sid = kw.get('ConferenceSid')
            call_sid = kw.get('CallSid')
            friendly = kw.get('FriendlyName')
            env = self._webhook_env()
            entry = self._entry_by_conference_name(env, friendly)
            if not entry:
                logger.info('bridge_status: no entry for conference %s', friendly)
                return ''

            # Capture conference_sid on the first event we see so all
            # downstream teardown calls go through SID instead of friendly name.
            if conference_sid and not entry.conference_sid:
                entry.sudo().write({'conference_sid': conference_sid})

            client = env['connect.settings'].get_client()

            if event == 'participant-join':
                # Determine if this CallSid is an agent dial or the caller.
                channel = env['connect.channel'].sudo().search([
                    ('sid', '=', call_sid)], limit=1)
                if channel and channel.is_queue_agent_dial:
                    # Agent: tiebreak via API list, NOT webhook order.
                    self._handle_agent_join(env, client, conference_sid, call_sid, entry)
                else:
                    logger.info('bridge_status: caller %s joined conference %s',
                                call_sid, conference_sid)
                return ''

            if event == 'participant-leave':
                # Distinguish agent leave (kick or normal end) from
                # caller leave. Agent leaves are a no-op for entry state —
                # the loser-kick path triggers participant-leave for the
                # kicked agent and we must NOT abandon the bridge.
                channel = env['connect.channel'].sudo().search([
                    ('sid', '=', call_sid)], limit=1)
                if channel and channel.is_queue_agent_dial:
                    logger.info('bridge_status: agent %s left conference %s; '
                                'no entry state change.', call_sid, conference_sid)
                    return ''
                # Caller leg leaving → abandon, but only if not yet connected.
                if entry.status == 'bridge_waiting':
                    entry._teardown_conference()
                    entry.write({
                        'status': 'abandoned',
                        'abandoned_at': fields.Datetime.now(),
                        'ended_at': fields.Datetime.now(),
                        'caller_connected': False,
                    })
                return ''

            if event == 'conference-end':
                # Full conference end: only abandon if never connected.
                if entry.status == 'bridge_waiting':
                    entry.write({
                        'status': 'abandoned',
                        'abandoned_at': fields.Datetime.now(),
                        'ended_at': fields.Datetime.now(),
                        'caller_connected': False,
                    })
                return ''

            return ''
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('bridge_status failed kw=%s', sanitize_payload(kw))
            return ''

    @route('/twilio/webhook/queue/bridge_caller_status/<int:entry_id>',
           methods=['POST'], type='http', auth='public', csrf=False)
    def bridge_caller_status(self, entry_id, **kw):
        """Caller-leg statusCallback. On terminal states while still in
        a bridge-waiting state, mark the task abandoned.

        B2 (1.7.1): rewritten to operate on connect.task; the legacy
        entry-side teardown helpers (_teardown_conference,
        _cancel_agent_channels) are gone — the dispatcher's
        ``_close_reservation_for_caller_leg`` covers the conference cleanup.
        """
        if not self.check_signature(kw):
            return ''
        try:
            env = self._webhook_env()
            task = env['connect.task'].sudo().browse(entry_id).exists()
            if not task:
                return ''
            status = kw.get('CallStatus', '')
            if status not in ('completed', 'failed', 'busy', 'no-answer', 'canceled'):
                return ''
            if task.state not in ('pending', 'offered'):
                return ''
            task.write({
                'state': 'abandoned',
                'abandoned_at': fields.Datetime.now(),
                'ended_at': fields.Datetime.now(),
            })
            return ''
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('bridge_caller_status failed entry_id=%s', entry_id)
            return ''

    @route('/twilio/webhook/queue/outbound_callback_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def outbound_callback_status(self, **kw):
        """statusCallback for direct_connect outbound legs.

        The direct-connect callback flow is no longer initiated; on a
        fresh install no rows match the outbound_call_sid lookup. The
        route is retained so any in-flight Twilio webhook still gets a
        clean 200 response.
        """
        if not self.check_signature(kw):
            return ''
        try:
            env = self._webhook_env()
            call_sid = kw.get('CallSid')
            task = env['connect.task'].sudo().search([
                ('outbound_call_sid', '=', call_sid),
            ], limit=1)
            if not task:
                return ''
            status = kw.get('CallStatus', '')
            if status in ('no-answer', 'busy', 'failed', 'canceled'):
                new_attempts = (task.callback_attempts or 0) + 1
                max_attempts = (
                    task.queue_id.retry_callback_max_attempts or 0)
                if max_attempts and new_attempts >= max_attempts:
                    task.write({
                        'state': 'failed',
                        'callback_attempts': new_attempts,
                        'ended_at': fields.Datetime.now(),
                    })
                else:
                    task.write({'callback_attempts': new_attempts})
            return ''
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('outbound_callback_status failed kw=%s', sanitize_payload(kw))
            return ''

    @route('/twilio/webhook/queue/rejoin_after_invalid', methods=['POST'],
           type='http', auth='public', csrf=False)
    def rejoin_after_invalid(self, **kw):
        """Press-1 rejoin handler after an invalid/expired/missing PIN.

        On Digits == '1' → re-emit the caller-conference TwiML for a target
        queue, creating a fresh task with a new entered_at (the caller has
        forfeited their saved position).

        Any other input (or no input) → Hangup.

        Invalid PIN must offer rejoin via DTMF, not just cut the caller off.
        """
        if not self.check_signature(kw):
            return '<Response><Say>Invalid Twilio request!</Say></Response>'
        try:
            digits = (kw.get('Digits') or '').strip()
            if digits != '1':
                return '<Response><Hangup/></Response>'
            env = self._webhook_env()
            caller_number = kw.get('From')
            # Resolve the rejoin target queue: prefer the queue the caller
            # was originally in (via their most-recent callback_requested
            # entry). Fall back to the first available queue.
            queue = self._resolve_rejoin_queue(env, caller_number)
            if not queue:
                logger.warning(
                    'rejoin_after_invalid: no queue resolvable for %s',
                    sanitize_payload({'caller_number': caller_number}).get(
                        'caller_number'))
                return self._global_prompt_response(
                    env, 'connect_enqueue.audio_sys_no_queue',
                    'Sorry, no queue is available right now.', hangup=True)
            # Re-emit the caller-conference TwiML — render() creates a fresh
            # task (new entered_at; the saved position is forfeit on rejoin)
            # and places the caller into the per-task conference. Pass the
            # live Twilio params so render() can correlate the caller leg
            # (CallSid / From) to the new task.
            return queue.render(kw)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('rejoin_after_invalid failed kw=%s', sanitize_payload(kw))
            return '<Response><Hangup/></Response>'

    @staticmethod
    def _resolve_rejoin_queue(env, caller_number):
        """Pick the queue to rejoin after a failed PIN. Prefers the queue
        of the caller's most recent task (any state); falls back to the
        first queue in the system.
        """
        Task = env['connect.task'].sudo()
        if caller_number:
            recent = Task.search([
                ('callback_number', '=', caller_number),
            ], order='entered_at desc', limit=1)
            if recent and recent.queue_id:
                return recent.queue_id
        return env['connect.queue'].sudo().search([], limit=1)

    @route('/twilio/webhook/queue/outbound_amd_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def outbound_amd_status(self, **kw):
        """AsyncAmdStatusCallback. machine_*/fax → revert without bridging;
        human/unknown → proceed (bridge has already started).

        'unknown' is treated as 'human': when Twilio cannot decide, the call
        is audibly in progress so bridging is the graceful path.
        Mis-classifying a real machine as unknown will at worst leak a few
        seconds of conference music; mis-classifying a real human as machine
        would drop a customer call.
        """
        if not self.check_signature(kw):
            return ''
        try:
            env = self._webhook_env()
            call_sid = kw.get('CallSid')
            answered_by = kw.get('AnsweredBy', 'unknown')
            # Lookup against connect.task.
            task = env['connect.task'].sudo().search([
                ('outbound_call_sid', '=', call_sid),
            ], limit=1)
            if not task:
                return ''
            if not (answered_by.startswith('machine_') or answered_by == 'fax'):
                # Human or unknown — let the dispatcher's bridge path proceed.
                try:
                    env['connect.dispatcher'].dispatch_task(task)
                except Exception as exc:
                    # dispatch_task is lock-heavy; concurrency conflicts must
                    # be replayed by the dispatcher, not stranded here.
                    reraise_if_concurrency_retry(exc)
                    logger.exception(
                        'Failed to redispatch task %s after AMD result',
                        task.id)
                return ''
            # Voicemail / fax — count the failed attempt + revert state.
            new_attempts = (task.callback_attempts or 0) + 1
            max_attempts = (task.queue_id.retry_callback_max_attempts or 0)
            if max_attempts and new_attempts >= max_attempts:
                task.write({
                    'state': 'failed',
                    'callback_attempts': new_attempts,
                    'ended_at': fields.Datetime.now(),
                })
            else:
                task.write({'callback_attempts': new_attempts})
            return ''
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('outbound_amd_status failed kw=%s', sanitize_payload(kw))
            return ''

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _play_prompt(target, audio, record, literal, env=None, seed_xmlid=None):
        """Render a caller prompt onto a VoiceResponse/Gather via connect.audio
        with an always-present literal say-fallback.

        ``audio`` may be an empty per-queue field; when empty and ``seed_xmlid``
        is given, the seeded global record (resolved via env.ref) is tried
        before the literal. Reads run under sudo because the webhook user
        cannot create connect.audio.utterance rows. Never raises — a missing or
        mis-rendered audio degrades to the literal, never to a dropped prompt.

        Exception to "never raises": transient PG concurrency errors
        (utterance-row create conflicts) propagate via
        ``reraise_if_concurrency_retry`` — swallowing one would leave the
        transaction aborted and lose the whole request's writes at commit;
        the framework replay re-renders the prompt cleanly.
        """
        rec = audio
        if not rec and env is not None and seed_xmlid:
            rec = env.ref(seed_xmlid, raise_if_not_found=False)
        if rec:
            try:
                rec.sudo().play_on(target, record=record)
                return
            except Exception as exc:
                reraise_if_concurrency_retry(exc)
                logger.exception('caller prompt play_on failed xmlid=%s',
                                 seed_xmlid)
        target.say(literal)

    @staticmethod
    def _global_prompt_response(env, seed_xmlid, literal, *,
                                hangup=False, pause=None):
        """Full ``<Response>`` for a GLOBAL (not queue-specific) system prompt,
        rendered from a seeded connect.audio by xmlid with literal fallback."""
        from twilio.twiml.voice_response import VoiceResponse
        response = VoiceResponse()
        QueueWebhookController._play_prompt(
            response, None, None, literal, env=env, seed_xmlid=seed_xmlid)
        if pause is not None:
            response.pause(length=pause)
        if hangup:
            response.hangup()
        return str(response)

    def _twiml_bridge_entry(self, entry):
        """Build the TwiML that hands the caller to the conference.

        S3: Use VoiceResponse end-to-end (no string splicing). This sets
        method='POST' on the <Dial> action — Twilio's default is GET, which
        would break our signature-checked POST routes.
        """
        from twilio.twiml.voice_response import VoiceResponse
        response = VoiceResponse()
        self._play_prompt(
            response, entry.queue_id.welcome_back_audio_id, entry,
            'Welcome back. We are connecting you to an agent.',
            env=entry.env,
            seed_xmlid='connect_enqueue.audio_welcome_back')

        bridge_status_url = entry.queue_id._bridge_url('bridge_status')
        bridge_wait_url = entry.queue_id._bridge_url(f'bridge_wait/{entry.id}')
        caller_status_url = entry.queue_id._bridge_url(f'bridge_caller_status/{entry.id}')

        dial = response.dial(action=caller_status_url, method='POST')
        dial.conference(
            entry.conference_name,
            start_conference_on_enter=False,
            end_conference_on_exit=False,
            wait_url=bridge_wait_url,
            wait_method='POST',
            status_callback=bridge_status_url,
            status_callback_event='start end join leave mute',
            status_callback_method='POST',
        )
        return str(response)

    def _twiml_gather_pin(self, env, caller_number=None):
        """Re-enter the PIN-gather loop (no Digits / first call). Wrapped in
        Gather; if no input arrives within timeout, fall through to the
        rejoin offer rather than hanging up (B6).

        No task is in scope here (the caller has not yet matched a PIN), so the
        queue is resolved best-effort from caller_number; the prompt audio is
        the resolved queue's pin_entry_prompt_audio_id, falling back to the
        seeded global record and then the literal."""
        from twilio.twiml.voice_response import VoiceResponse
        response = VoiceResponse()
        action_url = self._absolute_webhook_url(env, 'verify_pin')
        gather = response.gather(num_digits=6, action=action_url, method='POST', timeout=8)
        queue = self._resolve_rejoin_queue(env, caller_number)
        self._play_prompt(
            gather, queue.pin_entry_prompt_audio_id if queue else None, None,
            'Welcome back. Please enter your six digit P. I. N.',
            env=env, seed_xmlid='connect_enqueue.audio_pin_entry_prompt')
        # Timeout / no input — offer rejoin via Gather (B6).
        self._append_rejoin_gather(env, response, queue=queue, entry=None)
        return str(response)

    def _twiml_invalid_pin(self, env, caller_number=None):
        """Invalid-PIN response: play the (best-effort) prompt, then offer
        press-1 rejoin via DTMF Gather.

        No matching task exists for a non-matching PIN, so the queue is
        resolved best-effort from caller_number for its pin_invalid_audio_id;
        falls back to the seeded global record then the literal."""
        from twilio.twiml.voice_response import VoiceResponse
        response = VoiceResponse()
        queue = self._resolve_rejoin_queue(env, caller_number)
        self._play_prompt(
            response, queue.pin_invalid_audio_id if queue else None, None,
            'Sorry, that P. I. N. did not match.',
            env=env, seed_xmlid='connect_enqueue.audio_pin_invalid')
        self._append_rejoin_gather(env, response, queue=queue, entry=None)
        return str(response)

    def _twiml_expired_pin(self, queue, entry):
        """Expired-PIN response: play prompt then offer rejoin via Gather (B6)."""
        from twilio.twiml.voice_response import VoiceResponse
        env = self._webhook_env()
        response = VoiceResponse()
        ttl = queue.callback_pin_ttl_minutes if queue else 60
        self._play_prompt(
            response, queue.pin_expired_audio_id if queue else None, entry,
            f'Sorry, that P. I. N. has expired. '
            f'It was valid for {ttl} minutes.',
            env=env, seed_xmlid='connect_enqueue.audio_pin_expired')
        self._append_rejoin_gather(env, response, queue=queue, entry=entry)
        return str(response)

    def _append_rejoin_gather(self, env, response, queue, entry):
        """Splice a DTMF Gather offering press-1 rejoin onto an existing
        VoiceResponse. On no input → Hangup. The action route resolves
        a fresh entry on the configured rejoin queue. B6.
        """
        rejoin_url = self._absolute_webhook_url(env, 'rejoin_after_invalid')
        gather = response.gather(num_digits=1, action=rejoin_url, method='POST', timeout=8)
        self._play_prompt(
            gather, queue.rejoin_offer_audio_id if queue else None, entry,
            'Press 1 to rejoin the main queue, or hang up to end the call.',
            env=env, seed_xmlid='connect_enqueue.audio_rejoin_offer')
        # If gather times out, hang up.
        response.hangup()

    @staticmethod
    def _absolute_webhook_url(env, suffix):
        """Build an absolute Twilio URL on the queue webhook surface.

        Re-uses connect.queue._bridge_url's joining semantics without
        requiring a queue record (used in the PIN flow which has no queue
        context yet).
        """
        from urllib.parse import urljoin
        api_url = env['connect.settings'].sudo().get_param('api_url') or ''
        return urljoin(api_url, 'twilio/webhook/queue/' + suffix.lstrip('/'))

    @staticmethod
    def _entry_by_conference_name(env, friendly_name):
        """Conference room names follow `entry-{8hex}-{id}` — extract the
        id and look it up.

        B2 (1.7.1): the lookup target is now connect.task (the conference
        naming convention preserved for backwards-compat).
        """
        if not friendly_name:
            return None
        try:
            parts = friendly_name.rsplit('-', 1)
            entry_id = int(parts[-1])
        except (ValueError, IndexError):
            return None
        return env['connect.task'].sudo().browse(entry_id).exists()

    def _handle_agent_join(self, env, client, conference_sid, call_sid,
                           entry=None):
        """Resolve an agent participant-join into reservation acceptance.

        First-accept-wins is decided by ``reservation._accept()`` — a single
        atomic task claim — NOT by webhook ordering or a date_created
        tiebreak. The leg that calls ``_accept`` first flips the task to
        ``assigned`` and returns True; every later join (a different ringing
        agent under ring_all, or the winner's own second endpoint) sees a
        non-offered reservation, returns False, and is kicked from the
        conference. Losing reservations and their ringing legs are revoked
        and canceled inside ``_accept``; this only reconciles the conference
        roster.

        ``entry`` is accepted for call-site compatibility (bridge_status
        passes the task) but is unused — the reservation is resolved from
        the joining leg's channel.
        """
        channel = env['connect.channel'].sudo().search(
            [('sid', '=', call_sid)], limit=1)
        if not channel or not channel.is_queue_agent_dial:
            # The caller (or an unknown participant) — leave in conference.
            return

        res = channel.reservation_id
        won = False
        if res and res.state == 'offered':
            try:
                won = res._accept()
            except Exception as exc:
                # A concurrency conflict during _accept must NOT demote the
                # winning leg to won=False — that path kicks the agent from
                # the conference. Re-raise so the request replays and the
                # accept is decided on a clean transaction.
                reraise_if_concurrency_retry(exc)
                logger.exception(
                    '[reservation] event=accept_on_join_failed '
                    'reservation_id=%s call_sid=%s', res.id, call_sid)
                won = False

        if won:
            # Pin the answered leg as THE connected leg so the terminal-
            # status close path acts on this leg's hangup only, not on a
            # canceled redundant endpoint of the same reservation.
            if res.agent_call_sid != call_sid:
                res.sudo().write({'agent_call_sid': call_sid})
            # Winner: make sure we're audible and drop our own redundant
            # endpoint(s) so only the answered leg remains in the room.
            try:
                client.conferences(conference_sid).participants(
                    call_sid).update(muted=False)
            except Exception:
                logger.exception('Failed to unmute winner %s in conf %s',
                                 call_sid, conference_sid)
            try:
                res._cancel_dial_legs(except_sid=call_sid)
            except Exception:
                logger.warning(
                    'Failed to cancel redundant legs for reservation %s',
                    res.id)
            return

        # Not the winner (task already assigned, or this leg's reservation
        # was revoked/closed under the race) — remove from the conference.
        # Clear endConferenceOnExit FIRST: a ring_all loser that actually
        # joined (rare race before its ringing leg was canceled) carries
        # endConferenceOnExit=true, so a bare kick would tear down the room
        # the caller + winner are bridged in. Best-effort; the kick proceeds
        # regardless.
        try:
            client.conferences(conference_sid).participants(
                call_sid).update(end_conference_on_exit=False)
        except Exception:
            logger.info(
                'Could not clear endConferenceOnExit for non-winner %s in '
                'conf %s (likely already gone)', call_sid, conference_sid)
        try:
            client.conferences(conference_sid).participants(call_sid).delete()
        except Exception:
            logger.warning('Failed to kick non-winner %s from conf %s',
                           call_sid, conference_sid)

    @route('/twilio/webhook/queue/task_conference_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def task_conference_status(self, **kw):
        """Conference statusCallback for standard (non-bridge) tasks.

        Two jobs:

        1. Capture the Conference SID into ``connect.task.conference_sid``
           on the first event — required for supervisor monitor / coach /
           barge to resolve the Twilio Conference Participant API for ALL
           accepted tasks, not just bridge tasks.
        2. On ``participant-join`` of an agent leg, drive reservation
           acceptance + the first-accept-wins conference reconciliation
           (``_handle_agent_join``). This is the accept path for the
           ``<Dial><Conference>`` dispatch flow — Twilio does NOT send a
           ``DequeingCallSid`` for conference dials, so the legacy
           channel.on_call_status accept gate never fires here.

        FriendlyName follows ``task-{8hex}-{id}`` (set in
        :meth:`connect.dispatcher._dial_agent_standard`). Idempotent.
        """
        if not self.check_signature(kw):
            return ''
        try:
            env = self._webhook_env()
            friendly = kw.get('FriendlyName') or ''
            conference_sid = kw.get('ConferenceSid') or ''
            event = kw.get('StatusCallbackEvent') or ''
            call_sid = kw.get('CallSid') or ''
            if not friendly or not conference_sid:
                return ''
            try:
                parts = friendly.rsplit('-', 1)
                task_id = int(parts[-1])
            except (ValueError, IndexError):
                logger.info(
                    'task_conference_status: cannot parse task id from '
                    'friendly_name=%s', friendly)
                return ''
            task = env['connect.task'].sudo().browse(task_id).exists()
            if not task:
                return ''
            if not task.conference_sid:
                task.write({'conference_sid': conference_sid})
                logger.info(
                    '[supervisor] event=task_conference_sid_captured '
                    'task_id=%s conference_sid=%s',
                    task.id, conference_sid)
            if event == 'participant-join' and call_sid:
                channel = env['connect.channel'].sudo().search(
                    [('sid', '=', call_sid)], limit=1)
                if channel and channel.is_queue_agent_dial:
                    client = env['connect.settings'].get_client()
                    self._handle_agent_join(
                        env, client, conference_sid, call_sid, task)
                else:
                    # Caller (or supervisor) joined. Clear any redirect guard
                    # so a later genuine hangup is treated as an abandon.
                    if task.caller_redirected_at:
                        task.write({'caller_redirected_at': False})
                    logger.info(
                        '[webhooks] event=caller_conference_join '
                        'task_id=%s sid=%s', task.id, call_sid)
            elif event in ('participant-leave', 'conference-end'):
                self._handle_caller_conference_exit(env, task, call_sid, event)
            return ''
        except Exception as exc:
            # This route is a second entry into the abandon-vs-close lock
            # ordering via _abandon_while_holding / reservation._close. A
            # deadlock here must not be swallowed — silently returning 200
            # (or 500 on commit of an aborted transaction) loses conference
            # state. Re-raise so service.model.retrying replays the request.
            reraise_if_concurrency_retry(exc)
            logger.exception(
                'task_conference_status failed kw=%s', sanitize_payload(kw))
            return ''

    def _handle_caller_conference_exit(self, env, task, call_sid, event):
        """Detect a caller who LEFT the per-task conference while still
        holding (no agent yet) and mark the task abandoned.

        This is the standard-path analogue of the old <Enqueue> on_action
        QueueResult=hangup handling — re-expressed against the conference.

        - Agent-leg leaves are never an abandon (ring_all loser kick or a
          normal post-bridge end).
        - Only pending/offered tasks abandon; an ASSIGNED (connected) task is
          instead FINALIZED to 'completed' here as a redundant, idempotent
          finalize signal — so a missed/duplicated caller callstatus webhook
          can never strand a connected task in 'assigned'. This drives the
          same close path as the callstatus webhook (close the accepted
          reservation as 'completed' -> reservation._close completes the task
          and wraps the agent). Both signals are idempotent: _close's per-agent
          advisory lock + ``state == 'closed'`` guard make the double-fire a
          clean no-op (no SerializationFailure escapes).
        - A DELIBERATE REST redirect of the caller out of the conference
          (overflow action / callback-offer IVR) also fires participant-leave;
          ``caller_redirected_at`` guards against treating that as a hangup.
          We confirm the caller leg is actually terminal before abandoning.
        """
        if call_sid:
            channel = env['connect.channel'].sudo().search(
                [('sid', '=', call_sid)], limit=1)
            if channel and channel.is_queue_agent_dial:
                logger.info(
                    '[webhooks] event=agent_conference_leave task_id=%s '
                    'sid=%s', task.id, call_sid)
                return
        if task.state == 'assigned':
            # Connected call ending. Only the CALLER leg leaving (or a full
            # conference-end) finalizes; a supervisor monitor/coach/barge leg
            # leaving must NOT tear down a live call. The caller leg is
            # identified by task.caller_sid.
            is_caller_exit = (
                event == 'conference-end'
                or not call_sid
                or call_sid == task.caller_sid)
            if is_caller_exit:
                res = task.current_reservation_id
                if res and res.state == 'accepted':
                    try:
                        res._close('completed')
                    except Exception as exc:
                        # _close's advisory-lock + closed-guard makes the
                        # DOUBLE-fire a no-op, but a deadlock on the FIRST
                        # fire still needs the framework replay — swallowed,
                        # it strands the connected task in 'assigned'.
                        reraise_if_concurrency_retry(exc)
                        logger.exception(
                            '[webhooks] event=conference_exit_finalize_failed '
                            'task_id=%s sid=%s', task.id, call_sid)
                    else:
                        logger.info(
                            '[webhooks] event=conference_exit_finalized '
                            'task_id=%s sid=%s', task.id, call_sid)
            return
        if task.state not in ('pending', 'offered'):
            return
        caller_sid = call_sid or task.caller_sid
        if task.caller_redirected_at:
            age = (fields.Datetime.now()
                   - task.caller_redirected_at).total_seconds()
            if age < 180 and not self._caller_leg_terminal(env, caller_sid):
                logger.info(
                    '[webhooks] event=caller_exit_redirect_ignored '
                    'task_id=%s event=%s', task.id, event)
                return
        task._abandon_while_holding('caller_left_conference')

    @staticmethod
    def _caller_leg_terminal(env, caller_sid):
        """Return True when the caller's Twilio call leg is in a terminal
        state (genuinely gone) — used to distinguish a hangup from a
        deliberate in-conference->IVR redirect.

        Fails toward True (treat as gone/abandon) on any lookup error: the
        overwhelmingly common participant-leave is a real hangup, and a
        stranded pending task is worse than a rare false-abandon.
        """
        if not caller_sid:
            return True
        try:
            client = env['connect.settings'].get_client()
            status = client.calls(caller_sid).fetch().status
            return status in (
                'completed', 'failed', 'busy', 'no-answer', 'canceled')
        except Exception:
            logger.exception(
                '[webhooks] event=caller_leg_fetch_failed sid=%s', caller_sid)
            return True

    @route('/twilio/webhook/queue/supervisor_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def supervisor_status(self, **kw):
        """Supervisor leg statusCallback.

        Closes the open ``connect.supervisor.audit`` row when the supervisor
        leg terminates (statusCallbackEvent='completed'). Without this the
        4-hour health-check WARNING fires on every legitimate session
        because audit rows never close.

        Activity transition rollback: best-effort restore the supervisor's
        Ready activity. Surfaces of failure stay logged but never block
        the audit close.
        """
        if not self.check_signature(kw):
            return ''
        try:
            env = self._webhook_env()
            call_sid = kw.get('CallSid') or ''
            status = kw.get('CallStatus') or ''
            if not call_sid:
                return ''
            if status not in ('completed', 'failed', 'busy',
                              'no-answer', 'canceled'):
                return ''
            audit = env['connect.supervisor.audit'].sudo().close_open_audit(
                call_sid)
            if audit:
                # Restore supervisor to Ready (best-effort).
                ready = env.ref(
                    'connect_enqueue.activity_ready', raise_if_not_found=False)
                if ready:
                    try:
                        audit.supervisor_id.set_activity(ready.id)
                    except Exception as exc:
                        # Best-effort covers genuine transition failures only;
                        # a swallowed concurrency error would also lose the
                        # audit close at commit (aborted transaction).
                        reraise_if_concurrency_retry(exc)
                        logger.exception(
                            '[supervisor] event=supervisor_ready_restore_failed '
                            'audit_id=%s supervisor_id=%s',
                            audit.id, audit.supervisor_id.id)
            return ''
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception(
                'supervisor_status failed kw=%s', sanitize_payload(kw))
            return ''

    ALLOWED_QUEUE_METHODS = frozenset(['on_action', 'render_wait_app'])

    @route('/twilio/webhook/queue/<int:q_id>/<string:method>', methods=['POST'], type='http', auth='public', csrf=False)
    def queue_webhook_generic(self, q_id, method, **kw):
        """
        Generic webhook endpoint that calls queue methods dynamically.
        Legacy endpoint for backward compatibility.
        """
        if not self.check_signature(kw):
            return '<Response><Say>Invalid Twilio request!</Say></Response>'
        if method not in self.ALLOWED_QUEUE_METHODS:
            logger.error('queue_webhook_generic: rejected disallowed method %s for queue %s', method, q_id)
            return '<Response><Hangup/></Response>'
        try:
            queue = request.env['connect.queue'].with_user(request.env.ref("connect.user_connect_webhook"))
            res = getattr(queue, method)(q_id, kw)
            return f'{res}'
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('queue_webhook_generic failed for queue=%s method=%s CallSid=%s',
                             q_id, method, kw.get('CallSid'))
            return '<Response><Hangup/></Response>'
