# -*- coding: utf-8 -*-
from odoo import api, models

from .card_detector import TEXT_FIELDS


class Call(models.Model):
    _name = 'connect.call'
    _inherit = ['connect.call', 'connect.learning.target']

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
