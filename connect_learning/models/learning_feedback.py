# -*- coding: utf-8 -*-
"""Reviewer verdicts on a stored transcript. Positions only, never the words."""
import hashlib

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from odoo.addons.connect.models import card_guard

from ..learning import features

REVIEW_FIELDS = ('transcript', 'voicemail_transcript')
REVIEW_MODELS = {'connect.recording': 'recording_id', 'connect.call': 'call_id'}


def _sha(text):
    return hashlib.sha256((text or '').encode()).hexdigest()


class LearningFeedback(models.Model):
    _name = 'connect.learning.feedback'
    _description = 'Connect classifier feedback'
    _order = 'id desc'

    recording_id = fields.Many2one(
        'connect.recording', ondelete='cascade', help='Recording reviewed.')
    call_id = fields.Many2one('connect.call', ondelete='cascade', help='Call reviewed.')
    field = fields.Selection(
        [('transcript', 'Transcript'), ('voicemail_transcript', 'Voicemail transcript')],
        required=True, default='transcript', help='Text reviewed.')
    char_start = fields.Integer(readonly=True, help='Where the selection starts.')
    char_end = fields.Integer(readonly=True, help='Where the selection ends.')
    token_first = fields.Integer(required=True, help='First word selected.')
    token_last = fields.Integer(required=True, help='Last word selected.')
    kind = fields.Selection(
        [('pan', 'Card number'), ('pan_partial', 'Partial card number'),
         ('cvc', 'Security code'), ('expiry', 'Expiry date')],
        required=True, default='pan', help='What the selection holds, or was taken for.')
    verdict = fields.Selection(
        [('confirm', 'Confirm'), ('reject', 'Reject'), ('add', 'Add')], required=True,
        help='Add masks the selection now. Reject teaches the classifier and never unmasks.')
    span_source = fields.Char(help='Detector that made the finding being judged.')
    reviewer_id = fields.Many2one(
        'res.users', readonly=True, default=lambda self: self.env.user, help='Who reviewed.')
    text_sha256 = fields.Char(required=True, help='Digest of the text the reviewer saw.')
    state = fields.Selection(
        [('recorded', 'Recorded'), ('applied', 'Applied'), ('stale', 'Text changed')],
        readonly=True, default='recorded', help='What became of the verdict.')
    example_id = fields.Many2one(
        'connect.learning.example', readonly=True, ondelete='set null',
        help='Training example made from the verdict.')
    company_id = fields.Many2one(
        'res.company', default=lambda self: self.env.company, help='Company of the reviewer.')

    @api.constrains('recording_id', 'call_id')
    def _check_target(self):
        for feedback in self:
            if bool(feedback.recording_id) == bool(feedback.call_id):
                raise ValidationError(_('Feedback is about one recording or one call.'))

    @api.model
    def _source(self, res_model, res_id, field):
        if res_model not in REVIEW_MODELS or field not in REVIEW_FIELDS:
            raise UserError(_('This text cannot be reviewed.'))
        record = self.env[res_model].browse(res_id).exists()
        if not record or field not in record._fields:
            raise UserError(_('This text cannot be reviewed.'))
        record.check_access('read')
        return record

    @api.model
    def review_payload(self, res_model, res_id, field):
        """The stored text cut into words, for the word picker."""
        text = self._source(res_model, res_id, field)[field] or ''
        _tokens, places = card_guard._tokenize([text])
        items, end = [], 0
        for number, (_chunk, start, stop) in enumerate(places):
            if start > end:
                items.append({'text': text[end:start], 'index': None})
            word = text[start:stop]
            items.append({'text': word, 'index': number, 'label': word.startswith('[')})
            end = stop
        if end < len(text):
            items.append({'text': text[end:], 'index': None})
        return {'sha': _sha(text), 'items': items}

    @api.model_create_multi
    def create(self, vals_list):
        records = self.browse()
        for vals in vals_list:
            res_model = 'connect.recording' if vals.get('recording_id') else 'connect.call'
            field = vals.get('field', 'transcript')
            source = self._source(res_model, vals.get(REVIEW_MODELS[res_model]), field)
            vals = dict(vals, reviewer_id=self.env.user.id, state='recorded')
            text = source[field] or ''
            if vals.get('text_sha256') != _sha(text):
                vals['state'] = 'stale'
                records += super().create([vals])
                continue
            tokens, places = card_guard._tokenize([text])
            first, last = vals.get('token_first', -1), vals.get('token_last', -1)
            if not 0 <= first <= last < len(tokens):
                raise UserError(_('Select words of the text.'))
            vals.update(char_start=places[first][1], char_end=places[last][2])
            record = super().create([vals])
            record._apply(source, field, text, tokens, places)
            records += record
        return records

    def _labels(self, tokens, verdict_class):
        rule = features.classes_of(len(tokens), card_guard.scan(tokens))
        labels = rule.copy()
        labels[self.token_first:self.token_last + 1] = verdict_class
        return features.make_example(tokens, labels, rule)

    def _apply(self, source, field, text, tokens, places):
        self.ensure_one()
        Example = self.env['connect.learning.example']
        if self.verdict == 'add':
            example = Example._capture(
                source, field, self._labels(tokens, features.CLASS_ID[self.kind]),
                'review_confirmed', text=text)
            self._mask(source, field, text, places)
        elif self.verdict == 'reject':
            example = Example._capture(
                source, field, self._labels(tokens, 0), 'feedback', text=text)
        else:
            example = self._confirm(source, field)
        state = 'recorded' if self.verdict == 'confirm' and not example else 'applied'
        self.sudo().write({'example_id': example.id, 'state': state})

    def _confirm(self, source, field):
        """The weak label taken at transcription becomes a human one."""
        Example = self.env['connect.learning.example']
        recordings = source if source._name == 'connect.recording' else source.sudo().recording_ids
        weak = Example.sudo().search([
            ('source_model', '=', 'connect.recording'), ('source_id', 'in', recordings.ids),
            ('field', '=', field), ('origin', '=', 'rule')], limit=1)
        if not weak or not Example._consent():
            return Example.browse()
        return Example._capture(
            source, field, weak._load()[0], 'review_confirmed', text=source[field])

    def _mask(self, source, field, text, places):
        """Replace the selection by its label, here and in every copy of the text."""
        hit = card_guard.Hit(self.kind, self.token_first, self.token_last)
        masked = card_guard._replace([text], places, [hit])[0]
        record = source.sudo()
        copies = [record]
        if record._name == 'connect.recording':
            copies += [record.call] if record.call else []
        else:
            copies += list(record.recording_ids)
        recordings = self.env['connect.recording'].sudo()
        for copy in copies:
            if copy != record and (field not in copy._fields or copy[field] != text):
                continue
            copy.write({field: masked})
            recordings |= copy if copy._name == 'connect.recording' else copy.recording_ids
        # The audio still says it, at a time nothing here knows.
        recordings._record_backstop_hits(
            {field: [card_guard.TextHit(self.kind, 0, 0, 'high')]})
        self.env['connect.learning.redaction'].sudo().create({
            'source_model': source._name, 'source_id': source.id, 'field': field,
            'kind': self.kind, 'offsets': '%d-%d' % (
                places[self.token_first][1],
                places[self.token_first][1] + len(card_guard._label(hit)))})
