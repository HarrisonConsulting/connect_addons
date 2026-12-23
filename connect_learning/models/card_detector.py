# -*- coding: utf-8 -*-
"""The version in use as an extra card detector, and re-checking records."""
import logging

from difflib import SequenceMatcher

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from odoo.addons.connect.models import card_guard

from ..learning import features, window

_logger = logging.getLogger(__name__)

FLAGS = 'connect_learning_flags'
TEXT_FIELDS = ('transcript', 'summary', 'voicemail_transcript')
# Loaded networks by database, version and weights.
_NETWORKS = {}
MAX_NETWORKS = 8


class CardDetector(models.AbstractModel):
    _inherit = 'connect.card.detector'

    @api.model
    def _promoted(self):
        Model = self.env['connect.learning.model'].sudo()
        if not Model._flag('card_model', True):
            return Model
        return Model.search(
            [('state', '=', 'promoted'), ('company_id', '=', self.env.company.id),
             ('kind', 'in', ('card_cnn', 'card_linear'))], order='kind', limit=1)

    @api.model
    def _extra_detectors(self):
        detectors = super()._extra_detectors()
        flags = self.env.cr.cache.setdefault(FLAGS, [])
        try:
            model = self._promoted()
            if not model:
                return detectors
            key = (self.env.cr.dbname, model.id, model.checksum)
            network = _NETWORKS.get(key)
            if network is None:
                network = model._network()
                if len(_NETWORKS) >= MAX_NETWORKS:
                    _NETWORKS.clear()
                _NETWORKS[key] = network
            threshold = model.threshold
        except Exception as error:
            _logger.warning('Card classifier not loaded: %s', type(error).__name__)
            flags.append('error')
            return detectors

        def learned(tokens):
            try:
                empty = [0] * len(tokens)
                probs = network.probs(features.make_example(tokens, rule=empty))
                if len(tokens) and ((probs.max(axis=1) < threshold)
                                    & (probs.max(axis=1) >= threshold / 2)).any():
                    flags.append('candidate')
                classes = window.classify(probs, threshold, features.filler_mask(tokens))
                return window.hits(classes, probs)
            except Exception as error:
                # Redaction never blocks: the rules still apply.
                _logger.warning('Card classifier failed: %s', type(error).__name__)
                flags.append('error')
                return []

        return detectors + [learned]

    @api.model
    def _detector_version(self):
        version = super()._detector_version()
        model = self._promoted()
        return '%s+%s' % (version, model.name) if model else version


def _label_ranges(before, after):
    """Character ranges in ``after`` of the labels that masking added."""
    matcher = SequenceMatcher(None, before, after, autojunk=False)
    changed = [(j1, j2) for tag, _i1, _i2, j1, j2 in matcher.get_opcodes() if tag != 'equal']
    ranges = []
    for match in card_guard._TOKEN_RE.finditer(after):
        if match.group('label') and any(
                match.start() < end and start < match.end() for start, end in changed):
            ranges.append('%d-%d' % match.span())
    return ','.join(ranges)


class LearningTarget(models.AbstractModel):
    """Records whose stored text the classifier can check again."""

    _name = 'connect.learning.target'
    _description = 'Record checked by the card classifier'

    learning_state = fields.Selection(
        [('ok', 'Checked'), ('candidate', 'Unsure finding'), ('error', 'Classifier failed')],
        readonly=True, copy=False,
        help='What the card classifier reported on the last check. A failure is retried hourly.')

    def _flag_learning(self, since):
        """Record on ``self`` what the classifier reported after ``since``."""
        new = self.env.cr.cache.get(FLAGS, [])[since:]
        state = 'error' if 'error' in new else 'candidate' if 'candidate' in new else False
        if state and self:
            self.sudo().write({'learning_state': state})

    def _learning_flag_mark(self):
        return len(self.env.cr.cache.setdefault(FLAGS, []))

    def _learning_recordings(self):
        """The recordings whose audio belongs to ``self``."""
        return self if self._name == 'connect.recording' else self.sudo().recording_ids

    def _learning_reapply(self, run=None, dry_run=False, retranscribe=False):
        """Mask again with the rules and the version in use.

        Returns ``(1 if the text changed or would, audio stretches queued)``.
        """
        self.ensure_one()
        record = self.sudo()
        detector = self.env['connect.card.detector']
        model = detector._promoted()
        Ledger = self.env['connect.learning.redaction'].sudo()
        mark = self._learning_flag_mark()
        extra = detector._extra_detectors()
        changes, entries, found = {}, [], {}
        for name in TEXT_FIELDS:
            if name not in record._fields or not record[name]:
                continue
            if run and not dry_run and Ledger.search_count([
                    ('model_id', '=', model.id), ('source_model', '=', self._name),
                    ('source_id', '=', self.id), ('field', '=', name)]):
                continue
            mask = card_guard.mask_html if name == 'summary' else card_guard.mask_text
            masked, hits = mask(record[name], extra)
            if not hits:
                continue
            changes[name] = masked
            found[name] = hits
            offsets = _label_ranges(str(record[name]), str(masked))
            for kind in sorted({hit.kind for hit in hits}):
                entries.append({
                    'run_id': run.id if run else False, 'model_id': model.id,
                    'source_model': self._name, 'source_id': self.id, 'field': name,
                    'kind': kind, 'offsets': offsets,
                    'count': sum(hit.kind == kind for hit in hits)})
        if dry_run:
            return int(bool(changes)), 0
        recordings = self._learning_recordings()
        before = recordings.sudo().card_span_ids
        if changes:
            record.write(changes)
            recordings._record_backstop_hits(found)
        if retranscribe and self._name == 'connect.recording' and record.recording_attachment:
            record._scan_for_card_data()
        added = recordings.sudo().card_span_ids - before
        for entry in entries:
            entry['span_ids'] = [(6, 0, added.filtered(lambda s: s.reason == entry['kind']).ids)]
        Ledger.create(entries)
        self._flag_learning(mark)
        if 'error' not in self.env.cr.cache.get(FLAGS, [])[mark:]:
            record.learning_state = 'ok'
        timed = added.filtered(lambda s: s.reason != 'unplaced')
        return int(bool(changes)), len(timed)

    def action_learning_recheck(self):
        if not self.env['connect.recording']._card_guard_enabled():
            raise UserError(_('Turn on card data removal in Connect settings first.'))
        self.check_access('read')
        changed = sum(record._learning_reapply()[0] for record in self)
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {'message': _('Card data masked on %s records.', changed)
                       if changed else _('No card data found.'),
                       'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'}},
        }

    @api.model
    def _cron_learning_retry(self, limit=100):
        for record in self.sudo().search([('learning_state', '=', 'error')], limit=limit):
            try:
                with self.env.cr.savepoint():
                    record._learning_reapply()
            except Exception as error:
                _logger.warning('Card re-check of %s %s failed: %s',
                                record._name, record.id, type(error).__name__)
