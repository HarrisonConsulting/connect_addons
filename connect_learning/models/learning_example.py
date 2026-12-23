# -*- coding: utf-8 -*-
"""Training examples: shapes of a transcript and its card labels, no text."""
import base64
import hashlib
import logging

from odoo import api, fields, models
from odoo.tools import hmac

from ..learning import features, store

_logger = logging.getLogger(__name__)

MANAGER = 'connect_learning.group_learning_manager'


def text_digest(env, text):
    """Digest of a stored text, keyed with the database secret.

    The text can hold digits a reviewer is about to mask, and a plain hash of
    it would let anyone who reads the masked copy try every value.
    """
    return hmac(env(su=True), 'connect_learning.text', text or '')


class LearningExample(models.Model):
    _name = 'connect.learning.example'
    _description = 'Connect classifier example'
    _order = 'id desc'

    origin = fields.Selection(
        [('synthetic', 'Synthetic'), ('rule', 'Rule detector'), ('feedback', 'Reviewer correction'),
         ('review_confirmed', 'Reviewer confirmed')],
        required=True, help='Who labelled the example.')
    split = fields.Selection(
        [('train', 'Training'), ('valid', 'Validation'), ('test', 'Test')],
        required=True, help='Set the example belongs to. A call stays in one set.')
    source_model = fields.Char(required=True, help='Model of the record it came from.')
    source_id = fields.Integer(required=True, help='Record it came from.')
    field = fields.Char(help='Text field it came from.')
    data = fields.Binary(
        attachment=True, groups=MANAGER, help='Shapes and labels as arrays.')
    feature_version = fields.Char(required=True, help='How the arrays were built.')
    text_sha256 = fields.Char(help='Keyed digest of the stored text when it was captured.')
    active = fields.Boolean(default=True, help='Inactive examples are not used.')
    company_id = fields.Many2one(
        'res.company', default=lambda self: self.env.company, help='Company of the call.')

    @api.model
    def _split_of(self, source_model, source_id):
        bucket = int(hashlib.sha256(
            ('%s:%s' % (source_model, source_id)).encode()).hexdigest(), 16) % 20
        return 'test' if bucket < 3 else 'valid' if bucket < 6 else 'train'

    @api.model
    def _consent(self):
        return self.env['connect.learning.model']._flag('train_on_own_data')

    @api.model
    def _capture(self, record, field, example, origin, text=None):
        """Store ``example`` for ``record`` when the data owner consented."""
        if not self._consent():
            return self.browse()
        key = [('source_model', '=', record._name), ('source_id', '=', record.id),
               ('field', '=', field), ('origin', '=', origin)]
        values = {
            'data': base64.b64encode(store.dump_example(example)),
            'feature_version': features.FEATURE_VERSION,
            'text_sha256': text_digest(self.env, text),
        }
        held = self.sudo().search(key, limit=1)
        if held and origin == 'rule':
            held.write(values)
            return held
        return self.sudo().create(dict(
            values, origin=origin, source_model=record._name, source_id=record.id, field=field,
            split=self._split_of(*self._split_key(record))))

    @api.model
    def _split_key(self, record):
        """The call a text belongs to, so its recordings and the call share a set."""
        if record._name == 'connect.recording' and record.sudo().call:
            record = record.sudo().call
        return record._name, record.id

    def _load(self):
        return [store.load_example(base64.b64decode(record.data))
                for record in self.sudo().with_context(bin_size=False)]
