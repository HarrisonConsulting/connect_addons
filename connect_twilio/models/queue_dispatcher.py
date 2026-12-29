# -*- coding: utf-8 -*-
"""Offering a queued call to an agent over Twilio: the agent leg joins the
task's conference, with an optional whisper before it."""

import logging
from urllib.parse import urljoin
from xml.sax.saxutils import escape as xml_escape

from odoo import api, models

from .twilio_api import RETRY

_logger = logging.getLogger(__name__)


class ConnectDispatcher(models.AbstractModel):
    _inherit = 'connect.dispatcher'

    @api.model
    def _dial_agent_standard(self, res):
        """Standard non-bridge dial. Creates a Twilio call to the agent's
        enabled channels (sip / client) and links the resulting CallSid to
        the reservation via agent_call_sid.

        On answer, channel.on_call_status looks up the reservation by
        (agent_id, agent_call_sid) and calls _accept().

        The agent leg renders TwiML that joins a per-task Conference room
        (NOT <Dial><Queue>), making the supervisor Conference Participant
        API reachable for ALL accepted tasks, not just bridge mode.
        Conference SID is captured on the first conference status webhook
        into ``task.conference_sid``.

        If ``task.queue_id.whisper_audio_id`` is configured, the agent
        leg starts with ``<Play>{whisper_url}</Play>`` BEFORE the
        ``<Dial><Conference>`` block. Tokens supported by the dynamic-audio
        substitution layer: ``{queue_name}``, ``{caller_name}``,
        ``{caller_number_spoken}``, ``{priority}``.
        """
        task = res.task_id
        agent = res.agent_id
        connect_user = agent.connect_user_id
        if not connect_user:
            _logger.warning(
                '[dispatcher] event=dial_skip reservation_id=%s '
                'reason=no_connect_user', res.id)
            return False

        try:
            client = self.env['connect.settings'].get_client()
        except Exception:
            _logger.exception(
                '[dispatcher] event=client_unavailable reservation_id=%s',
                res.id)
            return False

        api_url = self.env['connect.settings'].sudo().get_param('api_url') or ''
        record_status_url = urljoin(api_url, 'twilio/webhook/recordingstatus#' + RETRY.lstrip('&'))
        status_url = urljoin(api_url, 'twilio/webhook/callstatus')
        conf_status_url = urljoin(
            api_url, 'twilio/webhook/queue/task_conference_status')

        queue = task.queue_id

        # Stable conference room name. For the standard inbound voice path
        # this was already established at caller-entry (queue.render →
        # task._ensure_conference_name) so the caller is ALREADY holding in
        # this exact room; the agent leg must REUSE it, never mint a fresh
        # one. _ensure_conference_name is idempotent and also covers the
        # bridge / direct-dial paths where the caller entered another way.
        conference_name = task._ensure_conference_name()

        # Whisper TwiML — rendered against the task record so dynamic
        # tokens ({queue_name}, {caller_number_spoken}, {priority}) resolve.
        # Skip emit when whisper_audio_id is NULL (do NOT emit empty).
        whisper_xml = self._render_whisper_xml(task)

        record_args = (
            f' record="record-from-answer" '
            f'recordingStatusCallback="{xml_escape(record_status_url)}"'
            if queue.record_calls else '')

        # Conference flags:
        #   agent leg: endConferenceOnExit=true, muted=false, beep=false
        #   caller leg: endConferenceOnExit=false (handled in caller TwiML)
        twiml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Response>'
            f'{whisper_xml}'
            f'<Dial timeout="60"{record_args}>'
            f'<Conference startConferenceOnEnter="true" '
            f'endConferenceOnExit="true" muted="false" beep="false" '
            f'statusCallback="{conf_status_url}" '
            f'statusCallbackEvent="start end join leave" '
            f'statusCallbackMethod="POST">{conference_name}</Conference>'
            '</Dial>'
            '<Redirect/>'
            '</Response>'
        )

        # Caller ID — fallback chain: caller_number, queue default, system default.
        caller_id = task.caller_number
        if not caller_id:
            default_callerid = self.env['connect.twilio.outgoing_callerid'].search(
                [('is_default', '=', True)], limit=1)
            caller_id = default_callerid.number or False
        if not caller_id:
            _logger.warning(
                '[dispatcher] event=dial_skip reservation_id=%s '
                'reason=no_caller_id', res.id)
            return False

        targets = self.env['connect.carrier'].carrier_agent_targets(
            'twilio', connect_user)

        first_sid = None
        for to in targets:
            channel_type = to.split(':', 1)[0]
            try:
                call = client.calls.create(
                    twiml=twiml,
                    to=to,
                    from_=caller_id,
                    status_callback=status_url,
                    status_callback_event=[
                        'initiated', 'answered', 'completed'],
                    status_callback_method='POST',
                )
                if not first_sid:
                    first_sid = call.sid
                # Link EVERY leg to the reservation and stamp the agent so
                # channel.on_call_status / the conference winner-kick / the
                # leg-cancel path can resolve (reservation, agent) from any
                # leg — not just the first SID. Without this linkage the
                # answer/accept gates and the auto-ACW gate never fire and
                # ringing legs are never canceled.
                self.env['connect.channel'].sudo().create({
                    'sid': call.sid,
                    'parent_sid': task.caller_sid,
                    'called_pbx_user': connect_user.id,
                    'is_queue_agent_dial': True,
                    'queue_entry_id': task.id,
                    'reservation_id': res.id,
                })
            except Exception:
                _logger.exception(
                    '[dispatcher] event=dial_create_failed reservation_id=%s '
                    'channel=%s', res.id, channel_type)
        if first_sid:
            res.write({'agent_call_sid': first_sid})
        return bool(first_sid)

    @api.model
    def _dial_agent_for_bridge(self, res):
        """Conference-bridge dial — agent joins muted, etc.

        Bridge tasks flow through the standard dial path; the Conference
        is created at task-create time via task.conference_sid so the
        agent leg can join it directly.
        """
        return self._dial_agent_standard(res)

    @api.model
    def _render_whisper_xml(self, task):
        """Return ``<Play>...</Play>`` (or ``<Say>``) XML for the agent
        whisper, or ``''`` when the queue's ``whisper_audio_id`` is NULL.

        Tokens supported:
          {queue_name}            — task.queue_id.name
          {caller_name}           — task.caller_partner_id.name (or 'unknown caller')
          {caller_number_spoken}  — digit-by-digit caller_number
          {priority}              — 'VIP' if effective_priority >= 100 else 'standard'

        The ``connect.audio`` template engine renders {field.path} against
        the passed record by default. We synthesize the four custom tokens
        as a temporary write on the task (in-memory dict substitution).
        Implementation: render via ``audio.render(record=task)`` which
        produces a ``connect.audio.utterance`` (cached MP3 URL) wrapped in
        ``<Play>``. When source=twilio_tts (live <Say>), we emit a manual
        ``<Say>`` directly to avoid a round-trip through VoiceResponse.
        """
        audio = (task.queue_id._prompt_audio('whisper_audio_id')
                 if task and task.queue_id else None)
        if not audio:
            return ''

        # Build the synthetic substitution context. The tokens documented
        # in queue.whisper_audio_id help text are not native task fields,
        # so we resolve them here.
        digits = ' '.join(list(task.caller_number or '')) if task.caller_number else 'unknown'
        priority = 'VIP' if (task.effective_priority or 0) >= 100 else 'standard'
        caller_name = (
            task.caller_partner_id.name if task.caller_partner_id
            else (task.caller_number or 'unknown caller'))
        ctx = {
            'queue_name': task.queue_id.name or '',
            'caller_name': caller_name,
            'caller_number_spoken': digits,
            'priority': priority,
        }

        try:
            # Best-effort: use the audio's static_text and render directly.
            # We avoid the full audio.render() pipeline here because the
            # whisper template uses bespoke tokens (not field paths) and we
            # don't want to mutate task data just to satisfy the template
            # engine.
            text = (audio.static_text or '').format(**ctx)
        except Exception:
            _logger.exception(
                '[whisper] event=whisper_render_failed task_id=%s '
                'audio_id=%s', task.id, audio.id)
            return ''

        if not text:
            return ''

        # Source check: pre-rendered file vs live TTS.
        try:
            url = audio.get_play_url(record=task) if (
                audio.source != 'twilio_tts') else None
        except Exception:
            url = None

        if url:
            return f'<Play>{url}</Play>'
        # Live <Say> fallback. Use the Twilio default voice — full pronunciation
        # processing happens on the cached path; for whisper a plain <Say> is fine.
        from xml.sax.saxutils import escape as _xml_escape
        return f'<Say>{_xml_escape(text)}</Say>'
