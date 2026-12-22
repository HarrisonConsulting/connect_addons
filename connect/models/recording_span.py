# -*- coding: utf-8 -*-
"""Stretches of a recording that hold card data, without the data."""
from odoo import fields, models


class RecordingSpan(models.Model):
    _name = 'connect.recording.span'
    _description = 'Recording card data span'
    _order = 'recording, start_ms, id'

    recording = fields.Many2one(
        'connect.recording', required=True, ondelete='cascade', index=True,
        help='The recording this stretch belongs to.')
    start_ms = fields.Integer(help='Start of the stretch, in milliseconds of audio.')
    end_ms = fields.Integer(help='End of the stretch, in milliseconds of audio.')
    reason = fields.Selection(
        [
            ('pan', 'Card number'),
            ('pan_partial', 'Partial card number'),
            ('cvc', 'Security code'),
            ('expiry', 'Expiry date'),
            ('unplaced', 'Not placed in audio'),
        ],
        required=True,
        help='What was found. Not placed in audio: card data was in the text '
             'but no time is known, so nothing is silenced for it.')
    origin = fields.Selection(
        [('detected', 'Transcription'), ('backstop', 'Text written later')],
        required=True, default='detected',
        help='Whether the finding came from transcription or from a text write.')
    confidence = fields.Selection(
        [('high', 'High'), ('medium', 'Medium'), ('low', 'Low')],
        default='high', help='How sure the detector is of the finding.')
    detector_version = fields.Char(help='Version of the detector that found it.')
    placed_by = fields.Selection(
        [('word', 'Word times'), ('segment', 'Segment times'), ('none', 'No times')],
        required=True, default='word',
        help='Which timing the stretch comes from.')
