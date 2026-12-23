# -*- coding: utf-8 -*-
import logging

from odoo import api, models

from odoo.addons.connect.models.card_guard import Token

from ..learning import features
from .card_detector import TEXT_FIELDS

_logger = logging.getLogger(__name__)


class Recording(models.Model):
    _name = 'connect.recording'
    _inherit = ['connect.recording', 'connect.learning.target']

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

    def _guard_transcript(self, response):
        mark = self._learning_flag_mark()
        lines, rows = super()._guard_transcript(response)
        self._flag_learning(mark)
        if self._card_guard_enabled():
            self._capture_learning_example(response, lines)
        return lines, rows

    def _capture_learning_example(self, response, lines):
        """Keep the shapes of the raw words, labelled by the rules, with consent."""
        Example = self.env['connect.learning.example']
        if not Example._consent():
            return
        try:
            with self.env.cr.savepoint():
                words, segments, _duration = self._read_transcription(response)
                words, segments = self._drop_marked_words(words, segments)
                tokens = words
                if words:
                    number = 0
                    for word in words:
                        while (number + 1 < len(segments) and word.start_ms is not None
                               and segments[number + 1].start_ms is not None
                               and word.start_ms >= segments[number + 1].start_ms):
                            number += 1
                        word.segment = number
                else:
                    tokens = self._learning_tokens(segments)
                if tokens:
                    Example._capture(
                        self, 'transcript', features.make_example(tokens), 'rule', text=lines)
        except Exception as error:
            _logger.warning('Example not captured for recording %s: %s',
                            self.id, type(error).__name__)

    def _learning_tokens(self, segments):
        return [Token(word, segment=number)
                for number, segment in enumerate(segments) for word in segment.text.split()]
