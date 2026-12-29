# -*- coding: utf-8 -*-
"""The Twilio side of the queue: the conference waitUrl, the markup of the
queue's programs, and the REST calls that move a caller's leg."""

import json
import logging
from urllib.parse import urljoin

from twilio.base.exceptions import TwilioRestException

from odoo import api, fields, models

from odoo.addons.connect.models.settings import debug
from odoo.addons.connect.models.queue.log_utils import sanitize_payload
from odoo.addons.connect.tools import carrier as neutral
from odoo.addons.connect.tools.contact_contract import ContactRefused
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

from .twiml import pretty_xml

logger = logging.getLogger(__name__)

# Seconds Twilio has to connect, and to answer, when a caller is moved.
CALLER_MOVE_TIMEOUT = 5

# Twilio's own hold music, played when neither the queue nor the
# Default Hold Music URL setting names any.
TWILIO_HOLD_MUSIC = 'https://com.twilio.music.classical.s3.amazonaws.com/BusyStrings.mp3'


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

    def _wait_music_url(self, task):
        """A Twilio caller with no wait music configured hears Twilio's own
        hold music rather than silence."""
        url = super()._wait_music_url(task)
        if url or task._carrier_provider() != 'twilio':
            return url
        return TWILIO_HOLD_MUSIC

    @api.private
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
        q.write({'sid': request.get('QueueSid')})
        caller_sid = request.get('CallSid')
        queue_result = request.get('QueueResult', '')
        Task = self.env['connect.task'].sudo()
        if queue_result == 'hangup':
            event = self.env['connect.carrier'].carrier_event(
                'twilio', request, kind='caller_left')
            Task.on_carrier_event('twilio', event)
        elif queue_result == 'error':
            logger.error(
                'Queue %s error [%s] for caller %s: %s', q.name,
                request.get('ErrorCode', 'Unknown'), caller_sid,
                json.dumps(sanitize_payload(request), indent=2))
            task = Task.search([
                ('caller_sid', '=', caller_sid),
                ('queue_id', '=', q.id),
                ('state', 'in', ('pending', 'offered')),
            ], limit=1)
            if task:
                task._fail_holding('queue_error')

        if q.disconnect_app:
            return q.disconnect_app.render(request)
        else:
            return pretty_xml('<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>')

    @api.private
    @api.model
    def render_wait_app(self, q_id, request):
        """Conference WAIT loop for the standard inbound voice caller.

        The caller is ALREADY holding inside the per-task conference (placed
        there by :meth:`render`); this is the conference ``waitUrl`` Twilio
        re-requests while the caller waits for an agent. It returns only
        conference-waitUrl-legal verbs (``<Say>``/``<Play>``/``<Pause>``/
        ``<Redirect>``) — Twilio ignores ``<Gather>``/``<Record>``/
        ``<Hangup>`` for a waiting participant, so the queue's overflow and
        callback offer (connect.queue.on_hold) REST-redirect the caller leg
        out of the conference.

        connect.task is the single source of truth. The task is normally
        created in :meth:`render`; we resolve it here and create defensively
        (idempotent on caller_sid) so a waitUrl that fires first never drops
        the call.
        """
        debug(self, 'Render Wait App: {}'.format(json.dumps(request, indent=2)))
        q = self.sudo().browse(q_id)
        task = q._get_or_create_inbound_task(request)
        if not task:
            return self._twilio_markup((neutral.Pause(10),))
        return self._twilio_markup(q.on_hold('twilio', task, request))

    def _get_or_create_inbound_task(self, request):
        """The task of the inbound caller on Twilio leg `request['CallSid']`."""
        self.ensure_one()
        request = request or {}
        return self._admit_inbound_task(
            request.get('CallSid'), request.get('From'), request.get('From'),
            provider='twilio')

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

    def _push_twiml_to_call(self, caller_sid, twiml, task=None):
        """REST-redirect a live call leg to new TwiML (interrupts ``<Dial>``).

        Used to pull the caller OUT of the conference for the overflow action
        or the callback-offer IVR — flows that need verbs Twilio does not
        honor inside a conference waitUrl. Stamps ``caller_redirected_at`` so
        the conference participant-leave abandon path does not mistake the
        deliberate exit for a hangup. Logged-loud; never raises into the
        waitUrl response path.

        True when Twilio moved the leg, False when it refused, and None when
        its answer is unknown and the leg may have moved. The request is given
        CALLER_MOVE_TIMEOUT, so the waitUrl response still reaches Twilio.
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
            client.http_client.inner.timeout = CALLER_MOVE_TIMEOUT
        except Exception:
            logger.exception(
                '[webhooks] event=caller_redirect_no_client sid=%s queue_id=%s',
                caller_sid, self.id)
            return False
        try:
            client.calls(caller_sid).update(twiml=twiml)
            logger.info(
                '[webhooks] event=caller_redirected sid=%s queue_id=%s',
                caller_sid, self.id)
            return True
        except Exception as error:
            refused = isinstance(error, ContactRefused) or (
                isinstance(error, TwilioRestException) and 400 <= error.status < 500)
            logger.exception(
                '[webhooks] event=caller_redirect_failed sid=%s queue_id=%s '
                'refused=%s', caller_sid, self.id, refused)
            return False if refused else None

    def _play_queue_prompt(self, response, audio, record, literal,
                           seed=None):
        """Render a caller prompt onto a VoiceResponse/Gather via connect.audio
        with an always-present literal say-fallback. ``audio`` may be an empty
        per-queue field; when empty and ``seed`` is given, the seeded
        global record is tried before the literal. Never raises."""
        self.ensure_one()
        rec = audio
        if not rec and seed:
            rec = self._prompt_audio(None, seed)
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
                    'seed=%s', self.id, seed)
        response.say(
            literal, voice=self.env['connect.settings'].get_system_voice())

    @api.private
    def render(self, request=None, params=None):
        """Standard inbound voice entry point: admit the Twilio caller of
        `request` and park them in the task's conference, where the
        dispatcher dials the agents in."""
        self.ensure_one()
        event = self.env['connect.carrier'].carrier_event(
            'twilio', request or {}, kind='inbound')
        return self._twilio_markup(self.admit('twilio', event))

    @api.model
    def _twilio_markup(self, program):
        body, _mimetype = self.env['connect.carrier'].carrier_render(
            'twilio', program)
        return pretty_xml(body)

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

