# -*- coding: utf-8 -*-
"""Where a module adds its own card data detectors to the rules."""
from odoo import api, models

from .card_guard import DETECTOR_VERSION


class CardDetector(models.AbstractModel):
    _name = 'connect.card.detector'
    _description = 'Card data detectors'

    @api.model
    def _extra_detectors(self):
        """Callables ``tokens -> [Hit]`` whose hits add to the rule hits."""
        return []

    @api.model
    def _detector_version(self):
        """Version recorded on what the detectors find."""
        return DETECTOR_VERSION
