# -*- coding: utf-8 -*-
"""Twilio routing in the audio library's Where-Used and reachability graph.

Inbound Twilio numbers are entry points; numbers, callflows, choices,
extensions and TwiML bodies are the edges a call walks to reach an audio.
"""

from odoo import api, models


class Audio(models.Model):
    _inherit = 'connect.audio'

    def _audio_referrers(self):
        refs = super()._audio_referrers()
        refs.extend([
            ('connect.twilio.callflow', 'prompt_audio_id',
             lambda rec: True if rec.active else 'callflow archived'),
            ('connect.twilio.callflow', 'invalid_input_audio_id',
             lambda rec: True if rec.active else 'callflow archived'),
            ('connect.twilio.callflow', 'voicemail_audio_id',
             lambda rec: True if rec.active else 'callflow archived'),
            ('connect.twilio.callflow', 'after_hours_audio_id',
             lambda rec: True if rec.active else 'callflow archived'),
            # A TwiML body cites audios through audio('<uuid>'). A TwiML that
            # no extension reaches is a dead-prompt candidate.
            ('connect.twilio.twiml', 'referenced_audio_ids',
             lambda rec: True if rec.exten else 'twiml not wired to extension'),
        ])
        return refs

    @api.model
    def _reachability_entry_points(self):
        entries = list(super()._reachability_entry_points())
        entries.append(('connect.twilio.number', []))
        return entries

    @api.model
    def _reachability_successors(self, record):
        succ = list(super()._reachability_successors(record))
        model = record._name
        if model == 'connect.twilio.number':
            # Only one of user, callflow or twiml is the destination.
            if record.destination == 'user' and record.user:
                succ.append(('connect.user', record.user.id))
            elif record.destination == 'callflow' and record.callflow:
                succ.append(('connect.twilio.callflow', record.callflow.id))
            elif record.destination == 'twiml' and record.twiml:
                succ.append(('connect.twilio.twiml', record.twiml.id))
        elif model == 'connect.twilio.twiml':
            succ.extend(('connect.audio', aid)
                        for aid in record.referenced_audio_ids.ids)
        elif model == 'connect.twilio.callflow':
            for field_name in ('prompt_audio_id', 'invalid_input_audio_id',
                               'voicemail_audio_id', 'after_hours_audio_id'):
                if record[field_name]:
                    succ.append(('connect.audio', record[field_name].id))
            succ.extend(('connect.user', user.id) for user in record.ring_users)
            succ.extend(('connect.twilio.exten', choice.exten.id)
                        for choice in record.choices if choice.exten)
        elif model == 'connect.twilio.callflow_choice':
            if record.exten:
                succ.append(('connect.twilio.exten', record.exten.id))
        elif model == 'connect.twilio.exten':
            # model + res_id form the extension's destination.
            if record.model and record.res_id:
                succ.append((record.model, record.res_id))
        return succ
