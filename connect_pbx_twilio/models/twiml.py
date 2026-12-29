# -*- coding: utf-8 -*-
"""Audio-layer wiring for TwiML apps.

A TwiML body cites audios by UUID through the ``audio()`` helper. The helper,
the scan that turns those citations into a stored reference set, and the
TwiML's participation in the audio reachability graph belong to the audio layer.
"""

import logging
import re
from datetime import timedelta
from xml.etree import ElementTree

from markupsafe import Markup
from twilio.twiml.voice_response import VoiceResponse

from odoo import fields, models, api

from odoo.addons.connect.tools.concurrency import is_concurrency_error, reraise_if_concurrency_retry

logger = logging.getLogger(__name__)

_AUDIO_CALL_RE = re.compile(
    r'audio\(\s*[\'"]([0-9a-fA-F-]{36})[\'"]\s*\)')

# A body renders once per call, so a broken citation is noted at most this often.
NOTE_INTERVAL = timedelta(minutes=15)


class TwiML(models.Model):
    _name = 'connect.twilio.twiml'
    _inherit = ['connect.twilio.twiml', 'connect.audio.referrer.mixin', 'mail.thread']

    _audio_reference_fields = ('referenced_audio_ids',)
    _audio_reference_trigger_fields = ('twiml', 'twipy', 'code_type', 'exten')
    _audio_reachability_fields = ('twiml', 'twipy', 'code_type', 'exten')

    referenced_audio_ids = fields.Many2many(
        'connect.audio',
        compute='_compute_referenced_audio_ids',
        store=True,
        context={'active_test': False},
        string='Referenced Audio',
        help='Audios invoked by this TwiML via audio("<uuid>") tokens. '
             'Populated by scanning the template source on save; keeps the '
             'routing graph and Where-Used reflecting reality. Archived '
             'audios stay in the set (active_test off) — a body citing a '
             'retired audio is exactly what the "References Archived Audio" '
             'filter has to find. For code_type=model_method the set is '
             'always empty — model.method dispatch is ungoverned by the '
             'audio library.',
    )
    last_unresolved_logged_on = fields.Datetime(
        readonly=True, copy=False,
        help='When the chatter last noted an audio this TwiML could not play. '
             'Another note waits fifteen minutes.')

    @api.depends('twiml', 'twipy', 'code_type')
    def _compute_referenced_audio_ids(self):
        Audio = self.env['connect.audio'].sudo()
        for rec in self:
            if rec.code_type == 'twiml':
                body = rec.twiml or ''
            elif rec.code_type == 'twipy':
                body = rec.twipy or ''
            else:
                rec.referenced_audio_ids = [(5, 0, 0)]
                continue
            uuids = {u.lower() for u in _AUDIO_CALL_RE.findall(body)}
            if not uuids:
                rec.referenced_audio_ids = [(5, 0, 0)]
                continue
            audios = Audio.with_context(active_test=False).search(
                [('uuid', 'in', list(uuids))])
            hits = set(audios.mapped('uuid'))
            missing = uuids - hits
            if missing:
                logger.warning(
                    'connect.twilio.twiml#%s body references unknown audio uuids: %s',
                    rec.id, sorted(missing))
            rec.referenced_audio_ids = [(6, 0, audios.ids)]

    def _collect_referenced_audio_ids(self):
        """Override mixin default — our reference field is an M2m, not an m2o."""
        ids = set()
        for rec in self:
            ids.update(rec.referenced_audio_ids.ids)
        return ids

    def _template_names(self, request, params):
        return {**super()._template_names(request, params), 'audio': self._audio_helper(request, params)}

    def _audio_helper(self, request, params):
        """``audio(uuid, record=None)``: the verbs that play a library audio, for a TwiML body.

        A dynamic audio takes its values from RECORD, else from the ``record``
        of the request or its params. The caller always hears something: an
        archived audio, and one that is unknown or does not render, play the
        library's fallback messages instead, and the chatter says so.
        """
        self.ensure_one()
        ambient = request.get('record') or params.get('record')

        def audio(uuid, record=None):
            uuid = str(uuid or '')
            found = self.env['connect.audio'].sudo().with_context(active_test=False).search(
                [('uuid', '=', uuid.lower())], limit=1)
            if found and (found.state == 'archived' or not found.active):
                return self._play_fallback('archived', uuid, found)
            verbs = found and self._audio_verbs(found, record or ambient)
            return verbs or self._play_fallback('failed' if found else 'unresolved', uuid, found)

        return audio

    def _audio_verbs(self, audio, record=None):
        """The TwiML verbs that play AUDIO, or None when it does not render."""
        response = VoiceResponse()
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                audio.play_on(response, record=record)
            # The verbs join the response of the body that cites the audio.
            return ''.join(
                ElementTree.tostring(verb, encoding='unicode')
                for verb in ElementTree.fromstring(str(response))) or None
        except Exception as error:
            reraise_if_concurrency_retry(error)
            logger.error('TwiML application %s could not play audio %s (%s)',
                         self.id, audio.id, type(error).__name__)
            return None

    def _play_fallback(self, reason, uuid, audio):
        """The verbs of the message played in place of an audio, noted in the chatter."""
        logger.warning('TwiML audio fallback reason=%s twiml=%s uuid=%s', reason, self.id, uuid)
        key = 'fallback.archived' if reason == 'archived' else 'fallback.unresolved'
        fallback = self.env['connect.audio'].sudo().search([('system_key', '=', key)], limit=1)
        self._note_fallback(reason, uuid, audio)
        verbs = fallback and self._audio_verbs(fallback)
        if not verbs:
            logger.error('TwiML application %s: the fallback audio %s is missing or does not play', self.id, key)
            return '<!-- fallback audio missing -->'
        return verbs

    def _note_fallback(self, reason, uuid, audio):
        """Say in the chatter that a fallback played: on an archived audio itself, else on this TwiML.

        A note is worth neither an error nor a wait to the caller on the line,
        so a record another call is noting is skipped.
        """
        self.ensure_one()
        record, stamp = (audio, 'last_fallback_logged_on') if reason == 'archived' else (
            self.sudo(), 'last_unresolved_logged_on')
        now = fields.Datetime.now()
        if record[stamp] and record[stamp] > now - NOTE_INTERVAL:
            return
        if reason == 'archived':
            body = Markup('<p>A call reached this archived audio and heard the fallback message instead. '
                          'It is cited by %s.</p>') % self._get_html_link()
        elif reason == 'failed':
            body = Markup('<p>The audio %s could not be played. The caller heard the fallback message '
                          'instead.</p>') % audio._get_html_link()
        else:
            body = Markup('<p>No audio has the UUID <code>%s</code>. The caller heard the fallback message '
                          'instead.</p>') % uuid
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                if not record.try_lock_for_update(allow_referencing=True):
                    return
                record.message_post(body=body, message_type='notification', subtype_xmlid='mail.mt_note')
                record[stamp] = now
        except Exception as error:
            # Not replayed: the call goes on without the note.
            if is_concurrency_error(error):
                logger.info('TwiML application %s: another call wrote first, the audio fallback is not noted', self.id)
            else:
                logger.exception('TwiML application %s could not note an audio fallback', self.id)
