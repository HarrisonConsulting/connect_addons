# -*- coding: utf-8 -*-

import logging
from odoo.http import request, Controller, route
from odoo.addons.connect.models.queue.log_utils import sanitize_payload
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

logger = logging.getLogger(__name__)


class QueueWebhookController(Controller):
    """Webhook handlers for queue operations"""

    @staticmethod
    def check_signature(data):
        """Verify Twilio request signature"""
        settings = request.env['connect.settings'].sudo()
        return settings._validate_twilio_request(request.httprequest, data)

    @staticmethod
    def _event(env, params, kind=None):
        return env['connect.carrier'].carrier_event('twilio', params, kind=kind)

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
            # signal AND leaves the transaction aborted (see connect.tools.concurrency.reraise_if_concurrency_retry).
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
                    'audio_sys_please_hold',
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
            logger.info('Caller status update: %s -> %s',
                        kw.get('CallSid'), kw.get('CallStatus'))
            env = self._webhook_env()
            env['connect.task'].on_carrier_event(
                'twilio', self._event(env, kw, kind='caller_status'))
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

        caller_number = kw.get('From')
        env = self._webhook_env()
        try:
            task = env['connect.task'].accept_callback_offer(
                kw.get('CallSid'), caller_number)
            if not task:
                # Don't leak full PSTN number — log a redacted hash digest.
                logger.warning(
                    'No queue task found for callback request from %s',
                    sanitize_payload({'caller_number': caller_number}).get(
                        'caller_number'))
                return self._global_prompt_response(
                    env, 'audio_sys_no_queue_entry',
                    'Sorry, we could not find your queue entry.', hangup=True)
            from twilio.twiml.voice_response import VoiceResponse
            voice = VoiceResponse()
            if task.queue_id.callback_mode == 'pin_rejoin':
                self._play_prompt(
                    voice, task.queue_id._prompt_audio('callback_pin_saved_audio_id'), task,
                    'Your position in the queue has been saved. We will send '
                    'you a message with your P. I. N. Call back and enter your '
                    'P. I. N. to rejoin at your saved position. Thank you.',
                    env=env,
                    seed='audio_callback_pin_saved')
            else:
                # direct_connect mode
                self._play_prompt(
                    voice, task.queue_id._prompt_audio('callback_saved_audio_id'), task,
                    'Your position in the queue has been saved. We will call '
                    'you back when an agent is available. Thank you.',
                    env=env,
                    seed='audio_callback_saved')
            voice.hangup()
            return str(voice)
        except Exception as exc:
            # A concurrency conflict on the callback writes must be replayed
            # by service.model.retrying, not converted into a "sorry, there
            # was an error" prompt with the callback state silently lost.
            reraise_if_concurrency_retry(exc)
            logger.exception('Error requesting callback')
            return self._global_prompt_response(
                env, 'audio_sys_callback_error',
                'Sorry, there was an error processing your callback request.',
                hangup=True)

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

        result = env['connect.task'].rejoin_by_pin(
            pin, caller_number, leg_ref=kw.get('CallSid'))

        if result is False:
            return self._twiml_invalid_pin(env, caller_number)

        if result == 'expired':
            holder = env['connect.task'].sudo().search([
                ('callback_pin', '=', pin),
                ('callback_number', '=', caller_number),
            ], limit=1)
            queue = holder.queue_id if holder else env['connect.queue']
            return self._twiml_expired_pin(queue, holder)

        return self._twiml_bridge_entry(result)

    # ------------------------------------------------------------------
    # Bridge conference lifecycle routes
    # ------------------------------------------------------------------

    @route('/twilio/webhook/queue/bridge_wait/<int:entry_id>',
           methods=['POST'], type='http', auth='public', csrf=False)
    def bridge_wait(self, entry_id, **kw):
        """waitUrl handler for the bridge (PIN-rejoin) conference: the
        queue decides the hold (its max-wait ceiling runs from the PIN
        redemption that started this hold) and the markup ``<Redirect/>``s
        so Twilio asks again. The URL keeps ``entry_id`` for in-flight
        webhook URLs; it is the connect.task id.
        """
        if not self.check_signature(kw):
            return '<Response><Say>Invalid Twilio request!</Say></Response>'
        try:
            env = self._webhook_env()
            task = env['connect.task'].sudo().browse(entry_id).exists()
            if not task:
                return '<Response><Hangup/></Response>'
            return task.queue_id.on_hold('twilio', task, kw)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('bridge_wait failed entry_id=%s', entry_id)
            return '<Response><Pause length="30"/></Response>'

    @route('/twilio/webhook/queue/bridge_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def bridge_status(self, **kw):
        """Conference statusCallback of a rejoined caller's bridge room."""
        if not self.check_signature(kw):
            return ''
        try:
            env = self._webhook_env()
            entry = self._entry_by_conference_name(env, kw.get('FriendlyName'))
            if not entry:
                logger.info('bridge_status: no entry for conference %s',
                            kw.get('FriendlyName'))
                return ''
            env['connect.task'].on_carrier_event(
                'twilio', self._event(env, kw), task=entry)
            return ''
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('bridge_status failed kw=%s', sanitize_payload(kw))
            return ''

    @route('/twilio/webhook/queue/bridge_caller_status/<int:entry_id>',
           methods=['POST'], type='http', auth='public', csrf=False)
    def bridge_caller_status(self, entry_id, **kw):
        """Dial action of a rejoined caller's leg: a caller gone while
        still holding has abandoned."""
        if not self.check_signature(kw):
            return ''
        try:
            env = self._webhook_env()
            task = env['connect.task'].sudo().browse(entry_id).exists()
            if task:
                env['connect.task'].on_carrier_event(
                    'twilio', self._event(env, kw, kind='caller_status'),
                    task=task)
            return ''
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('bridge_caller_status failed entry_id=%s', entry_id)
            return ''

    @route('/twilio/webhook/queue/outbound_callback_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def outbound_callback_status(self, **kw):
        """statusCallback for direct_connect outbound legs."""
        if not self.check_signature(kw):
            return ''
        try:
            env = self._webhook_env()
            env['connect.task'].on_carrier_event(
                'twilio', self._event(env, kw, kind='callback_status'))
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
            queue = env['connect.queue']._rejoin_queue(caller_number)
            if not queue:
                logger.warning(
                    'rejoin_after_invalid: no queue resolvable for %s',
                    sanitize_payload({'caller_number': caller_number}).get(
                        'caller_number'))
                return self._global_prompt_response(
                    env, 'audio_sys_no_queue',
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

    @route('/twilio/webhook/queue/outbound_amd_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def outbound_amd_status(self, **kw):
        """AsyncAmdStatusCallback: Twilio's answerer, which the queue reads
        as a person (connect) or a machine (a failed attempt)."""
        if not self.check_signature(kw):
            return ''
        try:
            env = self._webhook_env()
            env['connect.task'].on_carrier_event(
                'twilio', self._event(env, kw, kind='amd_result'))
            return ''
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            logger.exception('outbound_amd_status failed kw=%s', sanitize_payload(kw))
            return ''

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _play_prompt(target, audio, record, literal, env=None, seed=None):
        """Render a caller prompt onto a VoiceResponse/Gather via connect.audio
        with an always-present literal say-fallback.

        ``audio`` may be an empty per-queue field; when empty and ``seed``
        is given, the prompt seeded under that name (via _prompt_audio) is tried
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
        if not rec and env is not None and seed:
            rec = env['connect.queue']._prompt_audio(None, seed)
        if rec:
            try:
                rec.sudo().play_on(target, record=record)
                return
            except Exception as exc:
                reraise_if_concurrency_retry(exc)
                logger.exception('caller prompt play_on failed seed=%s',
                                 seed)
        target.say(literal)

    @staticmethod
    def _global_prompt_response(env, seed, literal, *,
                                hangup=False, pause=None):
        """Full ``<Response>`` for a GLOBAL (not queue-specific) system prompt,
        rendered from a seeded connect.audio by xmlid with literal fallback."""
        from twilio.twiml.voice_response import VoiceResponse
        response = VoiceResponse()
        QueueWebhookController._play_prompt(
            response, None, None, literal, env=env, seed=seed)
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
            response, entry.queue_id._prompt_audio('welcome_back_audio_id'), entry,
            'Welcome back. We are connecting you to an agent.',
            env=entry.env,
            seed='audio_welcome_back')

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
        queue = env['connect.queue']._rejoin_queue(caller_number)
        self._play_prompt(
            gather, queue._prompt_audio('pin_entry_prompt_audio_id') if queue else None, None,
            'Welcome back. Please enter your six digit P. I. N.',
            env=env, seed='audio_pin_entry_prompt')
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
        queue = env['connect.queue']._rejoin_queue(caller_number)
        self._play_prompt(
            response, queue._prompt_audio('pin_invalid_audio_id') if queue else None, None,
            'Sorry, that P. I. N. did not match.',
            env=env, seed='audio_pin_invalid')
        self._append_rejoin_gather(env, response, queue=queue, entry=None)
        return str(response)

    def _twiml_expired_pin(self, queue, entry):
        """Expired-PIN response: play prompt then offer rejoin via Gather (B6)."""
        from twilio.twiml.voice_response import VoiceResponse
        env = self._webhook_env()
        response = VoiceResponse()
        ttl = queue.callback_pin_ttl_minutes if queue else 60
        self._play_prompt(
            response, queue._prompt_audio('pin_expired_audio_id') if queue else None, entry,
            f'Sorry, that P. I. N. has expired. '
            f'It was valid for {ttl} minutes.',
            env=env, seed='audio_pin_expired')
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
            gather, queue._prompt_audio('rejoin_offer_audio_id') if queue else None, entry,
            'Press 1 to rejoin the main queue, or hang up to end the call.',
            env=env, seed='audio_rejoin_offer')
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

    @route('/twilio/webhook/queue/task_conference_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def task_conference_status(self, **kw):
        """Conference statusCallback for standard (non-bridge) tasks: the
        room's events go to the queue, which captures the Conference SID
        (supervisor listen, whisper and barge need it), decides the winning
        agent and the caller's abandonment. The task is the one whose
        conference_name is the FriendlyName."""
        if not self.check_signature(kw):
            return ''
        try:
            if not kw.get('FriendlyName') or not kw.get('ConferenceSid'):
                return ''
            env = self._webhook_env()
            env['connect.task'].on_carrier_event('twilio', self._event(env, kw))
            return ''
        except Exception as exc:
            # A deadlock in the abandon-versus-close lock ordering must not be
            # swallowed: re-raise so service.model.retrying replays the request.
            reraise_if_concurrency_retry(exc)
            logger.exception(
                'task_conference_status failed kw=%s', sanitize_payload(kw))
            return ''

    @route('/twilio/webhook/queue/supervisor_status', methods=['POST'],
           type='http', auth='public', csrf=False)
    def supervisor_status(self, **kw):
        """Supervisor leg statusCallback: closes the open
        connect.supervisor.audit row when the supervisor's leg ends."""
        if not self.check_signature(kw):
            return ''
        try:
            env = self._webhook_env()
            env['connect.task'].on_carrier_event(
                'twilio', self._event(env, kw, kind='supervisor_left'))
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
