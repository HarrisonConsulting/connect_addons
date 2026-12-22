# -*- coding: utf-8 -*-
"""The Twilio side of the queue: conference parking, the hold loop, overflow
and callback markup, and the REST calls that move a caller's leg."""

import json
import logging
from urllib.parse import urljoin

from odoo import api, fields, models
from odoo.exceptions import ValidationError

from odoo.addons.connect.models.settings import debug
from odoo.addons.connect.models.queue.log_utils import sanitize_payload
from odoo.addons.connect.models.queue.queue import DEFAULT_OVERFLOW_MESSAGE
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

from .twiml import pretty_xml

logger = logging.getLogger(__name__)

DEFAULT_WAIT_MUSIC = 'https://com.twilio.music.classical.s3.amazonaws.com/BusyStrings.mp3'


class Queue(models.Model):
    _inherit = 'connect.queue'

    sid = fields.Char('SID', readonly=True, help='Twilio Queue SID last reported by a legacy <Enqueue> callback.')

    wait_app = fields.Many2one('connect.twilio.twiml', string='Client Wait App', ondelete='restrict',
                               help='TwiML app played to the caller while waiting in queue')

    wait_url = fields.Char(compute='_get_urls', help='Conference waitUrl Twilio requests while the caller holds.')

    disconnect_app = fields.Many2one('connect.twilio.twiml', string='Client Disconnect App', ondelete='restrict',
                                     help='TwiML app executed when the caller leaves the queue')

    connect_app = fields.Many2one('connect.twilio.twiml', string='Agent Connect App', ondelete='restrict',
                                  help='TwiML app executed when an agent connects to the caller')

    exten = fields.Many2one('connect.twilio.exten', ondelete='set null', readonly=True,
                            help='Twilio extension that dials this queue.')

    exten_number = fields.Char(related='exten.number', help='Extension number that dials this queue.')

    def _get_urls(self):
        api_url = self.env['connect.settings'].get_param('api_url')
        for rec in self:
            rec.wait_url = urljoin(api_url, 'twilio/webhook/queue/{}/render_wait_app'.format(rec.id))

    @api.model
    def _bridge_url(self, suffix):
        """Build an absolute Twilio webhook URL on the bridge surface.

        Centralised so the conference TwiML, the caller-leg statusCallback,
        and the AMD/outbound-status callbacks all stay in sync with the
        controller routes registered in controllers/webhooks.py.
        """
        api_url = self.env['connect.settings'].sudo().get_param('api_url') or ''
        return urljoin(api_url, 'twilio/webhook/queue/' + suffix.lstrip('/'))

    def create_extension(self):
        self.ensure_one()
        return self.env['connect.twilio.exten'].create_extension(self, 'queue')

    @api.model
    def on_action(self, q_id, request):
        """LEGACY: ``<Enqueue action=...>`` callback for the old Twilio-Queue
        caller path.

        The standard inbound voice path no longer emits ``<Enqueue>`` (the
        caller now joins the per-task conference in :meth:`render`), so this
        is unreachable for new calls and abandon detection has moved to the
        conference statusCallback (controllers/webhooks.py::
        task_conference_status). Retained — with its route — only so any
        in-flight Twilio webhook from a call placed before the upgrade still
        gets a clean response. Do not wire new behavior here.

        QueueResult tells us why they left:
        - 'bridged': Connected to agent (success!)
        - 'hangup': Caller hung up (abandoned)
        - 'error': System error
        - 'redirected': Call was redirected
        - 'system-hangup': Twilio ended the call
        """
        q = self.sudo().browse(q_id)
        debug(self, 'On queue action: %s' % json.dumps(request, indent=2))

        # Update sid
        q.write({
            'sid': request.get('QueueSid'),
        })

        caller_sid = request.get('CallSid')
        queue_result = request.get('QueueResult', '')

        task = self.env['connect.task'].sudo().search([
            ('caller_sid', '=', caller_sid),
            ('queue_id', '=', q.id),
            ('state', 'in', ('pending', 'offered')),
        ], limit=1)

        if task:
            if queue_result == 'hangup':
                # Caller hung up while waiting.
                task.write({
                    'state': 'abandoned',
                    'ended_at': fields.Datetime.now(),
                    'abandoned_at': fields.Datetime.now(),
                })
                logger.info('Task %s abandoned - caller hung up', task.id)
            elif queue_result == 'error':
                error_code = request.get('ErrorCode', 'Unknown')
                error_msg = request.get('ErrorMessage', 'No message provided')
                full_error = f'Queue error [{error_code}]: {error_msg}'
                logger.error('Queue %s error for caller %s', q.name, caller_sid)
                logger.error('Error details: %s', full_error)
                logger.error(
                    'Full request: %s',
                    json.dumps(sanitize_payload(request), indent=2))
                task.write({
                    'state': 'failed',
                    'ended_at': fields.Datetime.now(),
                })
        else:
            if queue_result == 'error':
                error_code = request.get('ErrorCode', 'Unknown')
                error_msg = request.get('ErrorMessage', 'No message provided')
                logger.error(
                    'Queue %s error - no task found for caller %s',
                    q.name, caller_sid)
                logger.error('Error [%s]: %s', error_code, error_msg)
                logger.error(
                    'Full request: %s',
                    json.dumps(sanitize_payload(request), indent=2))

        if q.disconnect_app:
            return q.disconnect_app.render(request)
        else:
            return pretty_xml('<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>')

    @api.model
    def render_wait_app(self, q_id, request):
        """Conference WAIT loop for the standard inbound voice caller.

        The caller is ALREADY holding inside the per-task conference (placed
        there by :meth:`render`); this is the conference ``waitUrl`` Twilio
        re-requests while the caller waits for an agent. It returns only
        conference-waitUrl-legal verbs (``<Say>``/``<Play>``/``<Pause>``/
        ``<Redirect>``) — Twilio ignores ``<Gather>``/``<Record>``/
        ``<Hangup>`` for a waiting participant, so overflow + callback-offer
        are driven by REST-redirecting the caller leg out of the conference
        (see :meth:`_render_conference_wait`).

        connect.task is the single source of truth. The task is normally
        created in :meth:`render`; we resolve it here and create defensively
        (idempotent on caller_sid) so a waitUrl that fires first never drops
        the call.
        """
        debug(self, 'Render Wait App: {}'.format(json.dumps(request, indent=2)))
        q = self.sudo().browse(q_id)
        task = q._get_or_create_inbound_task(request)
        if not task:
            return pretty_xml(
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Response><Pause length="10"/></Response>')
        return q._render_conference_wait(task, request)

    def _get_or_create_inbound_task(self, request):
        """The task of the inbound caller on Twilio leg `request['CallSid']`."""
        self.ensure_one()
        request = request or {}
        task = self._admit_inbound_task(
            request.get('CallSid'), request.get('From'), request.get('From'))
        if task and not task.tool_id:
            tool = self.env['connect.tool'].sudo().search(
                [('adapter', '=', 'twilio')], limit=1)
            if tool:
                task.tool_id = tool
        return task

    def _conf_status_url(self):
        """Absolute URL of the standard-path conference statusCallback.

        Shared by the caller leg (queue.render) and the agent leg
        (dispatcher._dial_agent_standard) so all participant events for a
        task land on the same handler (controllers/webhooks.py::
        task_conference_status).
        """
        api_url = self.env['connect.settings'].sudo().get_param('api_url') or ''
        return urljoin(
            api_url, 'twilio/webhook/queue/task_conference_status')

    def _caller_conference_twiml(self, task):
        """Caller-leg TwiML: join the per-task conference and hold on the
        waitUrl until an agent (``startConferenceOnEnter=true``) joins.

        Conference flags (caller leg):
          startConferenceOnEnter=false — conference does NOT start (caller
            hears the waitUrl hold loop) until an agent joins.
          endConferenceOnExit=true     — caller hangup tears the room down,
            releasing the agent leg.
          beep=false                   — no join beep.

        The conference ``statusCallback`` drives caller abandon detection +
        Conference SID capture for supervisor monitor/coach/barge.
        """
        self.ensure_one()
        conference_name = task._ensure_conference_name()
        wait_url = self.wait_url
        conf_status_url = self._conf_status_url()
        # One-time entry greeting BEFORE the <Dial><Conference>: it plays once
        # on entry, then the caller joins the conference and hears the hold
        # loop. The conference XML below is left intact; we only prepend the
        # greeting verb.
        greeting_xml = self._greeting_verb_xml(task)
        twiml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Response>'
            f'{greeting_xml}'
            '<Dial>'
            f'<Conference startConferenceOnEnter="false" '
            f'endConferenceOnExit="true" beep="false" '
            f'waitUrl="{wait_url}" waitMethod="POST" '
            f'statusCallback="{conf_status_url}" '
            f'statusCallbackEvent="start end join leave" '
            f'statusCallbackMethod="POST">{conference_name}</Conference>'
            '</Dial>'
            '</Response>'
        )
        debug(self, 'Caller conference render: {}'.format(pretty_xml(twiml)))
        return pretty_xml(twiml)

    def _render_conference_wait(self, task, request):
        """Conference waitUrl body: overflow / callback-offer / position+music.

        Only ``<Say>``/``<Play>``/``<Pause>``/``<Redirect>`` are honored by
        Twilio for a waiting conference participant. Overflow and the
        callback-offer IVR (which need ``<Hangup>``/``<Record>``/``<Gather>``)
        are therefore performed by REST-redirecting the caller leg OUT of the
        conference; this handler returns the in-conference hold loop.
        """
        self.ensure_one()
        caller_sid = (
            (request.get('CallSid') if request else None) or task.caller_sid)

        # Max-wait overflow — re-evaluated every waitUrl re-poll (the
        # <Redirect/> loop), mirroring the old <Enqueue> wait loop. The
        # state guard stops a re-poll AFTER overflow already fired (state is
        # now timed_out / failed) from pushing a second overflow TwiML, which
        # could interrupt an in-progress voicemail <Record>.
        if (self.max_wait_time and self.max_wait_time > 0 and task.entered_at
                and task.state in ('pending', 'offered')):
            wait_duration = (
                fields.Datetime.now() - task.entered_at).total_seconds()
            if wait_duration >= self.max_wait_time:
                logger.info(
                    '[queue] event=conference_overflow task_id=%s queue_id=%s '
                    'wait=%ss max=%ss', task.id, self.id, int(wait_duration),
                    self.max_wait_time)
                overflow_twiml = self._handle_queue_overflow(task)
                self._push_twiml_to_call(caller_sid, overflow_twiml, task)
                return self._wait_hold_twiml(task)

        # Callback offer (set by an EWT workflow rule) — one-shot IVR.
        # Clear callback_offer_eligible BEFORE pushing the offer so a waitUrl
        # re-poll (the caller is REST-redirected out, then re-joins on no
        # input) does not see the flag still True and extract the caller again
        # — an infinite extraction loop that leaves a dialed agent in an empty
        # room. callback_offer_eligible is a stored, writable Boolean on
        # connect.task, so writing False is the correct one-shot guard.
        if (task.callback_offer_eligible
                and self._prompt_audio('callback_offer_audio_id')):
            logger.info(
                '[queue] event=conference_callback_offer task_id=%s '
                'queue_id=%s', task.id, self.id)
            task.sudo().write({'callback_offer_eligible': False})
            offer_twiml = self._render_callback_offer_twiml(task)
            self._push_twiml_to_call(caller_sid, offer_twiml, task)
            return self._wait_hold_twiml(task)

        # Custom wait app overrides the default loop.
        if self.wait_app:
            return self.wait_app.render(request)

        return self._wait_hold_twiml(task, announce_position=True)

    def _wait_hold_twiml(self, task, announce_position=False):
        """In-conference hold loop — conference-waitUrl-legal verbs only.

        Optionally announces queue position, plays the hold music, then
        ``<Redirect/>``s so Twilio re-requests the waitUrl (the re-poll loop
        that re-evaluates max-wait overflow each iteration).
        """
        self.ensure_one()
        parts = ['<?xml version="1.0" encoding="UTF-8"?>', '<Response>']
        if announce_position and task.entered_at:
            position = self.env['connect.task'].sudo().search_count([
                ('queue_id', '=', self.id),
                ('state', '=', 'pending'),
                ('entered_at', '<', task.entered_at),
            ]) + 1
            # Position 1 keeps the "You are next in line." literal in code;
            # position > 1 renders via the operator-managed position_audio_id
            # ({position} substituted in code — see _position_verb_xml).
            if position > 1:
                parts.append(self._position_verb_xml(task, position))
            else:
                parts.append('<Say>You are next in line.</Say>')
        parts.append(f'<Play>{self._get_wait_music_url(record=task)}</Play>')
        parts.append('<Redirect/>')
        parts.append('</Response>')
        return pretty_xml(''.join(parts))

    def _push_twiml_to_call(self, caller_sid, twiml, task=None):
        """REST-redirect a live call leg to new TwiML (interrupts ``<Dial>``).

        Used to pull the caller OUT of the conference for the overflow action
        or the callback-offer IVR — flows that need verbs Twilio does not
        honor inside a conference waitUrl. Stamps ``caller_redirected_at`` so
        the conference participant-leave abandon path does not mistake the
        deliberate exit for a hangup. Logged-loud; never raises into the
        waitUrl response path.
        """
        if not caller_sid:
            logger.warning(
                '[webhooks] event=caller_redirect_no_sid queue_id=%s', self.id)
            return False
        if task:
            try:
                task.sudo().write(
                    {'caller_redirected_at': fields.Datetime.now()})
            except Exception:
                logger.exception(
                    '[webhooks] event=caller_redirect_stamp_failed '
                    'task_id=%s', task.id)
        try:
            client = self.env['connect.settings'].get_client()
            client.calls(caller_sid).update(twiml=twiml)
            logger.info(
                '[webhooks] event=caller_redirected sid=%s queue_id=%s',
                caller_sid, self.id)
            return True
        except Exception:
            logger.exception(
                '[webhooks] event=caller_redirect_failed sid=%s queue_id=%s',
                caller_sid, self.id)
            return False

    def _render_callback_offer_twiml(self, task):
        """IVR branch when a callback workflow rule has fired.

        Plays the queue's callback_offer_audio_id (if configured), gathers
        a 1-key choice, and routes the caller into the request_callback
        handler. The choice is one-shot (caller stays or accepts; we do
        not re-offer mid-wait).

        This TwiML runs on the caller leg AFTER it has been REST-redirected
        OUT of the conference (a conference waitUrl cannot host a ``<Gather>``).
        On no input the caller is RE-JOINED into the same per-task conference
        so they resume holding for an agent.
        """
        from twilio.twiml.voice_response import VoiceResponse
        self.ensure_one()
        api_url = self.env['connect.settings'].sudo().get_param('api_url')
        callback_url = urljoin(
            api_url, 'twilio/webhook/queue/request_callback')
        response = VoiceResponse()
        gather = response.gather(
            num_digits=1, action=callback_url, method='POST', timeout=5)
        try:
            self._prompt_audio('callback_offer_audio_id').play_on(gather, record=task)
        except Exception:
            logger.exception(
                '[phase4] event=callback_offer_audio_failed '
                'task_id=%s queue_id=%s', task.id, self.id)
            gather.say(
                'Estimated wait exceeds our threshold. '
                'Press 1 to receive a callback when an agent is '
                'available, or stay on the line.')
        # No DTMF within the timeout → return the caller to the conference
        # hold (re-join the SAME per-task room). participant-join clears the
        # caller_redirected_at guard set when we redirected them out.
        conference_name = task._ensure_conference_name()
        dial = response.dial()
        dial.conference(
            conference_name,
            start_conference_on_enter=False,
            end_conference_on_exit=True,
            beep=False,
            wait_url=self.wait_url,
            wait_method='POST',
            status_callback=self._conf_status_url(),
            status_callback_event='start end join leave',
            status_callback_method='POST',
        )
        return pretty_xml(str(response))

    def _audio_verb_xml(self, audio, record, literal, fmt=None):
        """Return a single ``<Play>``/``<Say>`` verb (raw XML string) for a
        caller prompt, with an always-present literal ``<Say>`` fallback.

        Mirrors dispatcher._render_whisper_xml: a pre-rendered file/URL audio
        becomes ``<Play>url</Play>``; a twilio_tts audio becomes
        ``<Say>text</Say>``. ``fmt`` (a dict) applies str.format to the audio's
        static_text for SYNTHETIC tokens that are not connect.task field paths
        (e.g. {position}) — those audios must be is_dynamic=False so the
        connect.audio token validator does not reject them. When ``fmt`` is
        None and the audio is_dynamic, the native {field.path} template is
        resolved against ``record``. Never raises.
        """
        from xml.sax.saxutils import escape as _xml_escape
        if audio:
            try:
                # File/URL-backed audio (record/attachment/external_url) →
                # <Play>. twilio_tts has no media URL → fall through to <Say>.
                url = (audio.get_play_url(record=record)
                       if audio.source != 'twilio_tts' else None)
                if url:
                    return f'<Play>{url}</Play>'
                if fmt is not None:
                    text = (audio.static_text or '').format(**fmt)
                elif audio.is_dynamic:
                    text = audio._resolve_template(record)
                else:
                    text = audio.static_text or ''
                if text:
                    return f'<Say>{_xml_escape(text)}</Say>'
            except Exception:
                logger.exception(
                    '[queue] event=caller_prompt_render_failed queue_id=%s '
                    'audio_id=%s', self.id, audio.id)
        return f'<Say>{_xml_escape(literal)}</Say>'

    def _greeting_verb_xml(self, task):
        """One-time entry greeting verb XML. Resolves the per-queue
        greeting_audio_id, falling back to the seeded global record and then
        to a literal. Returns '' only when nothing at all is configured AND no
        seed exists (defensive — the seed ships with the module)."""
        self.ensure_one()
        literal = (
            'Thank you for calling. All of our agents are currently busy. '
            'Please hold and the next available agent will assist you.')
        audio = self._prompt_audio('greeting_audio_id', 'audio_queue_greeting')
        return self._audio_verb_xml(audio, task, literal)

    def _position_verb_xml(self, task, position):
        """Position-announcement verb XML for position > 1. {position} is a
        SYNTHETIC token (no connect.task field), so it is substituted via
        str.format here. Position 1 is handled by the caller as a literal."""
        self.ensure_one()
        literal = f'You are number {position} in the queue.'
        audio = self._prompt_audio('position_audio_id', 'audio_queue_position')
        return self._audio_verb_xml(
            audio, task, literal, fmt={'position': position})

    def _get_wait_music_url(self, record=None):
        self.ensure_one()
        wait_music = self._prompt_audio('wait_music_audio_id')
        if wait_music:
            try:
                play_url = wait_music.get_play_url(record=record)
                if play_url:
                    return play_url
            except ValidationError:
                logger.exception(
                    '[queue] event=wait_music_audio_failed queue_id=%s audio_id=%s',
                    self.id, wait_music.id)
        return DEFAULT_WAIT_MUSIC

    def _play_overflow_audio(self, response, holder, fallback_text):
        self.ensure_one()
        overflow_audio = self._prompt_audio('overflow_audio_id')
        if overflow_audio:
            try:
                overflow_audio.play_on(response, record=holder)
                return
            except ValidationError:
                logger.exception(
                    '[queue] event=overflow_audio_failed queue_id=%s audio_id=%s task_id=%s',
                    self.id, overflow_audio.id, holder.id)
        response.say(fallback_text, voice=self.env['connect.settings'].get_system_voice())

    def _play_queue_prompt(self, response, audio, record, literal,
                           seed_xmlid=None):
        """Render a caller prompt onto a VoiceResponse/Gather via connect.audio
        with an always-present literal say-fallback. ``audio`` may be an empty
        per-queue field; when empty and ``seed_xmlid`` is given, the seeded
        global record is tried before the literal. Mirrors the established
        _play_overflow_audio idiom. Never raises."""
        self.ensure_one()
        rec = audio
        if not rec and seed_xmlid:
            rec = self._prompt_audio(None, seed_xmlid)
        if rec:
            try:
                rec.sudo().play_on(response, record=record)
                return
            except Exception as exc:
                # "Never raises" applies to render failures only. A PG
                # concurrency error (utterance-row create conflict)
                # swallowed here leaves the transaction aborted and loses
                # the request's writes at commit — propagate for replay,
                # matching the controller-side _play_prompt contract.
                reraise_if_concurrency_retry(exc)
                logger.exception(
                    '[queue] event=caller_prompt_failed queue_id=%s '
                    'seed=%s', self.id, seed_xmlid)
        response.say(
            literal, voice=self.env['connect.settings'].get_system_voice())

    def _handle_queue_overflow(self, holder):
        """Handle caller who exceeded max wait time.

        `holder` is always a connect.task.
        """
        from twilio.twiml.voice_response import VoiceResponse
        self.ensure_one()
        response = VoiceResponse()

        if self.overflow_action == 'voicemail':
            self._play_overflow_audio(
                response, holder,
                'Please leave a message after the tone.')
            # Without a recordingStatusCallback the recording lands in
            # Twilio storage and is never ingested (A-06). Reuse the CE
            # voicemail route (mirroring connect/models/callflow.py): it
            # resolves the caller leg's connect.channel by CallSid and
            # files the recording on its connect.call — voicemail kanban,
            # storage transfer, notification email — no duplicate
            # ingestion path here.
            api_url = self.env['connect.settings'].sudo().get_param(
                'api_url')
            vm_status_url = urljoin(
                api_url, 'twilio/webhook/vm_recordingstatus')
            response.record(
                max_length=120, finish_on_key='#', play_beep=True,
                recording_status_callback=vm_status_url,
                recording_status_callback_method='POST')
            holder.write({
                'state': 'timed_out',
                'ended_at': fields.Datetime.now(),
            })
        elif self.overflow_action == 'callback':
            self._play_overflow_audio(
                response, holder,
                'All agents are unavailable right now.')
            # Route through the same mint+deliver path as the
            # caller-initiated callback offer, so the promise is real: the
            # caller gets a PIN and rejoins at their saved position, rather
            # than a callback that no live code makes
            # (check_and_call_pending_callbacks is a documented no-op).
            # Applies regardless of callback_mode — direct_connect
            # outbound initiation is unwired, so PIN rejoin is the only
            # callback mechanism that exists.
            holder.request_callback(holder.caller_number)
            self._play_queue_prompt(
                response, self._prompt_audio('overflow_callback_audio_id'), holder,
                'Your position in the queue has been saved. We will send '
                'you a message with your P. I. N. Call back and enter '
                'your P. I. N. to rejoin at your saved position. '
                'Goodbye.',
                seed_xmlid='audio_callback_pin_saved')
            response.hangup()
        else:  # hangup
            self._play_overflow_audio(
                response, holder, DEFAULT_OVERFLOW_MESSAGE)
            response.hangup()
            holder.write({
                'state': 'timed_out',
                'ended_at': fields.Datetime.now(),
            })

        logger.info(
            'Task %s overflow handled: action=%s, wait=%ss',
            holder.id, self.overflow_action, self.max_wait_time)
        return str(response)

    def render(self, request=None, params=None):
        """Standard inbound voice entry point.

        Places the caller into the per-task Twilio CONFERENCE (NOT an
        ``<Enqueue>`` Twilio Queue) so the caller and the agent — dialed into
        the SAME room by the dispatcher — actually bridge. The caller holds
        on the conference waitUrl until an agent joins. This replaces the
        legacy split where the caller sat in an <Enqueue> queue while the
        agent answered into an empty conference (dead air).
        """
        self.ensure_one()
        request = request or {}
        # The inbound number webhook runs as the restricted
        # ``connect.user_connect_webhook`` user, which cannot read
        # connect.queue.required.skill or write connect.task. Operate on a
        # sudo recordset for task creation + conference TwiML, mirroring
        # render_wait_app (which already sudo-browses the queue).
        queue = self.sudo()
        task = queue._get_or_create_inbound_task(request)
        if not task:
            logger.warning(
                '[webhooks] event=render_no_caller_sid queue_id=%s', queue.id)
            hold_xml = queue._audio_verb_xml(
                queue._prompt_audio(None, 'audio_sys_please_hold'),
                None, 'Please hold.')
            return pretty_xml(
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<Response>{hold_xml}'
                '<Pause length="5"/></Response>')
        return queue._caller_conference_twiml(task)

    def _call_customer_for_direct_connect(self, entry):
        """
        Call the customer back and bridge them into the per-entry conference.
        Used for direct-connect callback mode.

        The customer's leg, on answer, is parked in the same conference name
        (entry.conference_name) that the PIN-rejoin flow uses. Dispatch then
        proceeds via _dispatch_bridge_entry — exactly the same code path as
        a returning PIN-redeemer. This is what preserves the original
        entered_at against the agent pool.

        AMD is async + DetectMessageEnd; voicemail/fax answers are reverted
        in the outbound_amd_status webhook without bridging.
        """
        self.ensure_one()

        if entry.status != 'callback_pending':
            logger.warning(f'Entry {entry.id} not in callback_pending status, skipping direct connect')
            return

        client = self.env['connect.settings'].get_client()

        # Pre-cache prompts so the conference TwiML returns a stable URL.
        try:
            entry._precache_bridge_audio()
        except Exception:
            logger.exception('Pre-cache failed for entry %s; falling back to <Say>.', entry.id)

        # Get from number
        from_number_rec = self.env['connect.twilio.outgoing_callerid'].search(
            [('is_default', '=', True)], limit=1)
        from_number = from_number_rec.number or False

        bridge_status_url = self._bridge_url('bridge_status')
        bridge_wait_url = self._bridge_url(f'bridge_wait/{entry.id}')
        outbound_status_url = self._bridge_url('outbound_callback_status')
        outbound_amd_url = self._bridge_url('outbound_amd_status')

        # Build TwiML with VoiceResponse so welcome_back_audio_id can be
        # spliced in. Caller leg has endConferenceOnExit=false because we
        # tear down explicitly via the bridge_caller_status webhook so the
        # conference can outlive an early caller hangup mid-bridge.
        from twilio.twiml.voice_response import VoiceResponse
        response = VoiceResponse()
        welcome_audio = self._prompt_audio('welcome_back_audio_id')
        if welcome_audio:
            try:
                welcome_audio.play_on(response, record=entry)
            except Exception:
                logger.exception(
                    'welcome_back_audio_id play_on failed for entry %s; '
                    'falling back to <Say>.', entry.id)
                response.say('Hello! An agent is now available to help you. '
                             'Please hold while we connect you.')
        else:
            # Single-line escape hatch when audio is unconfigured.
            response.say('Hello! An agent is now available to help you. '
                         'Please hold while we connect you.')

        caller_status_url = self._bridge_url(
            f'bridge_caller_status/{entry.id}')
        # Dial-level statusCallback gives us caller-leg terminal events
        # so we can detect mid-bridge caller hangups. The call-level
        # status_callback below covers initiation/ringing/completed too.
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
        twiml = str(response)

        try:
            call = client.calls.create(
                to=entry.callback_number,
                from_=from_number,
                twiml=twiml,
                status_callback=outbound_status_url,
                status_callback_event=['initiated', 'ringing', 'answered', 'completed'],
                status_callback_method='POST',
                machine_detection='DetectMessageEnd',
                async_amd='true',
                async_amd_status_callback=outbound_amd_url,
                async_amd_status_callback_method='POST',
            )

            # Track the outbound leg in its own field so caller_sid stays
            # the original inbound CallSid for audit / lookups.
            # Entry transitions: callback_pending -> connecting on outbound
            # creation; -> bridge_waiting on Twilio in-progress + AMD human/unknown.
            entry.write({
                'outbound_call_sid': call.sid,
                'status': 'connecting',
                'caller_connected': True,
                'connecting_at': fields.Datetime.now(),
            })

            logger.info('Direct-connect callback initiated for entry %s, call SID: %s', entry.id, call.sid)

        except Exception as e:
            logger.exception('Failed to call customer for direct-connect callback: %s', e)
            # Don't mark failed — let the retry counter govern; revert to pending.
            entry.write({
                'callback_attempts': entry.callback_attempts + 1,
                'status': 'callback_pending',
            })
            raise


    def _prompt_audio(self, field_name, seed=None):
        """The recording the queue plays for a prompt, or None to speak it.

        `field_name` names the queue's own prompt setting and `seed` the
        shipped default. Without an audio library there are neither, and
        every prompt is spoken; connect_pbx supplies both.
        """
        return None
