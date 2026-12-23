# -*- coding: utf-8 -*-
from odoo import _, fields, models
from odoo.exceptions import UserError


class LearningBackfill(models.TransientModel):
    _name = 'connect.learning.backfill'
    _description = 'Apply a card classifier to stored calls'

    model_id = fields.Many2one(
        'connect.learning.model', required=True, domain=[('state', '=', 'promoted')],
        default=lambda self: self.env['connect.card.detector']._promoted(),
        help='Version in use to apply.')
    scope_recordings = fields.Boolean('Recordings', default=True, help='Include recordings.')
    scope_voicemails = fields.Boolean(
        'Voicemails', default=True, help='Include voicemail transcripts.')
    date_from = fields.Datetime(help='Only calls created from this time.')
    date_to = fields.Datetime(help='Only calls created up to this time.')
    dry_run = fields.Boolean(default=True, help='Count what would be masked and change nothing.')
    retranscribe = fields.Boolean(
        'Re-transcribe for audio',
        help='Send the audio to the transcription provider again so it can be silenced. '
             'The provider bills for this.')

    def action_start(self):
        self.ensure_one()
        self.env['connect.learning.model']._check_manager()
        if not self.env['connect.recording']._card_guard_enabled():
            raise UserError(_('Turn on card data removal in Connect settings first.'))
        if self.model_id.state != 'promoted' or self.model_id.company_id != self.env.company:
            raise UserError(_('Choose the version in use for this company.'))
        run = self.env['connect.learning.run'].sudo().create({
            'kind': 'backfill', 'model_id': self.model_id.id, 'dry_run': self.dry_run,
            'scope_recordings': self.scope_recordings, 'scope_voicemails': self.scope_voicemails,
            'date_from': self.date_from, 'date_to': self.date_to,
            'retranscribe': self.retranscribe, 'company_id': self.env.company.id})
        run._enqueue()
        return {
            'type': 'ir.actions.act_window', 'res_model': 'connect.learning.run',
            'res_id': run.id, 'view_mode': 'form',
        }
