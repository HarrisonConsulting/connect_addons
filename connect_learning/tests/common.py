# -*- coding: utf-8 -*-
import base64
import io
import random
import wave

import numpy as np

from odoo import Command

from odoo.addons.connect.models.card_guard import Token

from ..learning import cnn, features, store


def card_number(seed=None):
    """A fictional Luhn-valid Visa shape, made in memory only."""
    rng = random.Random(seed)
    digits = [4] + [rng.randrange(10) for _index in range(14)]
    total = sum(sum(divmod(value * (2 if index % 2 == 0 else 1), 10))
                for index, value in enumerate(reversed(digits)))
    return ''.join(map(str, digits + [(10 - total % 10) % 10]))


def card_words(number):
    return ['my', 'card', 'number', 'is'] + [number[i:i + 4] for i in range(0, 16, 4)] + ['thanks']


def tokens(words):
    return [Token(word) for word in words]


def silence(seconds=20):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(b'\x11\x11' * 8000 * seconds)
    return buffer.getvalue()


class LearningCase:
    """Set up shared by the tests that need records."""

    def setUp(self):
        super().setUp()
        self.env['connect.settings'].sudo().set_param('card_guard', True)
        self.params = self.env['ir.config_parameter'].sudo()
        self.params.set_param('connect_learning.card_model', 'True')
        self.params.set_param('connect_learning.train_on_own_data', 'False')
        self.env['connect.learning.model'].search([('state', '=', 'promoted')]).write(
            {'state': 'retired'})
        self.env.flush_all()

    def version(self, promoted=False, threshold=0.99, **values):
        """An untrained version with random weights."""
        network = cnn.CNN.create(np.random.default_rng(7))
        model = self.env['connect.learning.model']._create_version('card_cnn')
        model.write(dict({
            'weights': base64.b64encode(store.dump(network.params)),
            'checksum': store.checksum(network.params), 'threshold': threshold,
            'state': 'promoted' if promoted else 'trained',
            'feature_version': features.FEATURE_VERSION}, **values))
        return model

    def recording(self, **values):
        values.setdefault('status', 'completed')
        return self.env['connect.recording'].with_context(skip_transcription=True).create(values)

    def unguarded(self, **values):
        """A recording stored before card data removal was on."""
        settings = self.env['connect.settings'].sudo()
        settings.set_param('card_guard', False)
        record = self.recording(**values)
        settings.set_param('card_guard', True)
        return record

    def user_with(self, login, group):
        return self.env['res.users'].create({
            'name': login, 'login': '%s@example.com' % login,
            'group_ids': [Command.link(self.env.ref('base.group_user').id),
                          Command.link(self.env.ref(group).id)]})
