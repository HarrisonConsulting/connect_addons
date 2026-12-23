# -*- coding: utf-8 -*-
from odoo import api, fields, models

from ..learning import topics
from .card_detector import TEXT_FIELDS


class Call(models.Model):
    _name = 'connect.call'
    _inherit = ['connect.call', 'connect.learning.target']

    learning_member_ids = fields.One2many(
        'connect.learning.cluster.member', 'call_id', string='Clusters', readonly=True,
        groups='connect_learning.group_learning_manager',
        help='Places of this call in the call clusterings.')

    @api.model_create_multi
    def create(self, vals_list):
        mark = self._learning_flag_mark()
        records = super().create(vals_list)
        records._flag_learning(mark)
        return records

    def write(self, vals):
        if not any(vals.get(name) for name in TEXT_FIELDS):
            return super().write(vals)
        mark = self._learning_flag_mark()
        result = super().write(vals)
        self._flag_learning(mark)
        return result

    def _learning_call_rows(self):
        """One dict per call for clustering.

        A field another module adds is read when it is there; without it the
        key is left out and the matrix has no such column.
        """
        zone = self.env.company.partner_id.tz or self.env.user.tz or 'UTC'
        calls = self.with_context(tz=zone)
        channels = self.env['connect.channel']
        queued = 'queue_entry_id' in channels._fields
        rows = []
        for call in calls:
            started = fields.Datetime.context_timestamp(call, call.create_date)
            voicemail = bool(call.voicemail_url or call.voicemail_duration)
            agent = bool(call.answered_user or call.answered_pbx_user)
            row = {
                'duration': call.duration,
                'direction': call.direction,
                'status': call.status,
                'hour': started.hour,
                'weekday': started.weekday(),
                'voicemail': voicemail,
                'partner_known': bool(call.partner),
                'answered_by_agent': agent,
                'answered': call.status == 'completed' and not voicemail,
            }
            if 'call_result' in call._fields:
                row['result'] = call.call_result
                row['answered'] = call.call_result == 'answered'
            if 'voicemail_stage_id' in call._fields:
                row['voicemail_stage'] = call.voicemail_stage_id.name or None
            if 'ticket' in call._fields:
                row['has_ticket'] = bool(call.ticket)
            if 'lead' in call._fields:
                row['has_lead'] = bool(call.lead)
            rows.append(row)
        if queued:
            tasks = [call.channels.queue_entry_id[:1] for call in calls]
            # A database that has queued nothing collects no queue data.
            if any(tasks):
                for row, task in zip(rows, tasks):
                    row.update(
                        queued=bool(task), queue=task.queue_id.name or None,
                        wait=task.wait_seconds if task else 0,
                        abandoned=bool(task.abandoned_at))
        return rows

    def _learning_call_terms(self):
        """The content words of each call's stored, masked text."""
        documents = []
        for call in self:
            texts = [call.transcript] + call.recording_ids.mapped('transcript')
            if 'voicemail_transcript' in call._fields:
                texts.append(call.voicemail_transcript)
            # A call's transcript is often its recording's: read it once.
            documents.append(topics.terms(' '.join(dict.fromkeys(filter(None, texts)))))
        return documents
