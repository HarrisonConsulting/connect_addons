# -*- coding: utf-8 -*-
"""Background runs: training, fine-tuning and applying to stored calls."""
import logging

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)

CHANNEL = 'root.connect_learning'
BATCH = 200
TARGETS = ('connect.recording', 'connect.call')


class LearningRun(models.Model):
    _name = 'connect.learning.run'
    _description = 'Connect classifier run'
    _order = 'id desc'

    kind = fields.Selection(
        [('train', 'Training'), ('finetune', 'Fine-tuning'), ('evaluate', 'Evaluation'),
         ('backfill', 'Apply to stored calls')],
        required=True, help='What the run does.')
    state = fields.Selection(
        [('queued', 'Queued'), ('running', 'Running'), ('done', 'Done'), ('failed', 'Failed')],
        default='queued', required=True, help='Where the run is.')
    model_id = fields.Many2one(
        'connect.learning.model', help='Version the run trains or applies.')
    dry_run = fields.Boolean(help='Count what would be masked and change nothing.')
    scope_recordings = fields.Boolean(default=True, help='Include recordings.')
    scope_voicemails = fields.Boolean(default=True, help='Include voicemail transcripts.')
    date_from = fields.Datetime(help='Only calls created from this time.')
    date_to = fields.Datetime(help='Only calls created up to this time.')
    retranscribe = fields.Boolean(
        help='Send the audio to the transcription provider again to silence it. The provider bills for this.')
    scanned = fields.Integer(help='Records looked at.')
    would_redact = fields.Integer(help='Records that would change, in a dry run.')
    redacted = fields.Integer(help='Records changed.')
    audio_queued = fields.Integer(help='Audio stretches queued for silencing.')
    errors = fields.Integer(help='Records that failed and will be retried.')
    cursor_model = fields.Char(help='Model being walked, to resume from.')
    cursor_id = fields.Integer(help='Last record done, to resume from.')
    batch_size = fields.Integer(default=BATCH, help='Records per background job.')
    started_at = fields.Datetime(help='When the run started.')
    finished_at = fields.Datetime(help='When the run ended.')
    error_type = fields.Char(help='Kind of failure. Messages are not kept, they may quote text.')
    company_id = fields.Many2one(
        'res.company', default=lambda self: self.env.company, help='Company of the run.')

    def _enqueue(self):
        for run in self:
            run.with_delay(
                channel=CHANNEL, description=_('Connect Learning run %s', run.id))._run_job()

    def action_resume(self):
        self.env['connect.learning.model']._check_manager()
        failed = self.filtered(lambda run: run.state == 'failed')
        failed.write({'state': 'queued', 'error_type': False})
        failed._enqueue()
        return True

    def _run_job(self):
        self.ensure_one()
        run = self.sudo().with_company(self.company_id)
        if run.state == 'done':
            return
        run.write({'state': 'running', 'started_at': run.started_at or fields.Datetime.now()})
        if run.kind == 'backfill':
            run._backfill_batch()
            return
        try:
            with self.env.cr.savepoint():
                if run.kind == 'evaluate':
                    run.model_id._evaluate()
                else:
                    run.model_id._train()
                    if run.model_id._hyper().get('promote_on_pass') or run.model_id._flag('auto_promote'):
                        run.model_id._promote()
        except Exception as error:
            # The exception type only: its message may quote data.
            _logger.error('Learning run %s failed: %s', run.id, type(error).__name__)
            run.write({'state': 'failed', 'error_type': type(error).__name__,
                       'finished_at': fields.Datetime.now()})
            run.model_id.state = 'failed'
            return
        run.write({'state': 'done', 'finished_at': fields.Datetime.now()})

    # -- applying to stored calls -------------------------------------------

    def _targets(self):
        return [name for name, wanted in zip(TARGETS, (self.scope_recordings, self.scope_voicemails))
                if wanted]

    def _backfill_records(self, model_name):
        """The next records of ``model_name`` after the cursor."""
        domain = [('id', '>', self.cursor_id)]
        if self.date_from:
            domain.append(('create_date', '>=', self.date_from))
        if self.date_to:
            domain.append(('create_date', '<=', self.date_to))
        Model = self.env[model_name].sudo()
        if model_name == 'connect.call':
            if 'voicemail_transcript' not in Model._fields:
                return Model
            domain.append(('voicemail_transcript', '!=', False))
        return Model.search(domain, order='id', limit=self.batch_size or BATCH)

    def _backfill_batch(self):
        """One batch from the cursor, then the job for the next."""
        self.ensure_one()
        targets = self._targets()
        model_name = self.cursor_model or (targets and targets[0])
        while model_name:
            records = self._backfill_records(model_name)
            if records:
                break
            later = targets[targets.index(model_name) + 1:] if model_name in targets else []
            model_name = later[0] if later else None
            self.write({'cursor_model': model_name, 'cursor_id': 0})
        if not model_name:
            self.write({'state': 'done', 'finished_at': fields.Datetime.now()})
            return
        totals = dict.fromkeys(('scanned', 'would_redact', 'redacted', 'audio_queued', 'errors'), 0)
        for record in records:
            totals['scanned'] += 1
            try:
                with self.env.cr.savepoint():
                    changed, queued = record._learning_reapply(
                        run=self, dry_run=self.dry_run, retranscribe=self.retranscribe)
            except Exception as error:
                _logger.warning('Learning run %s, %s %s: %s',
                                self.id, model_name, record.id, type(error).__name__)
                totals['errors'] += 1
                if not self.dry_run:
                    record.learning_state = 'error'
                continue
            totals['would_redact' if self.dry_run else 'redacted'] += changed
            totals['audio_queued'] += queued
        values = {name: self[name] + value for name, value in totals.items()}
        self.write(dict(values, cursor_model=model_name, cursor_id=records[-1].id))
        self._enqueue()
