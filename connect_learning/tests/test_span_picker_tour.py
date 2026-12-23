# -*- coding: utf-8 -*-
from odoo.tests import HttpCase, tagged

from .common import LearningCase


@tagged('post_install', '-at_install')
class TestSpanPickerTour(LearningCase, HttpCase):

    def test_add_masks_the_selection(self):
        record = self.recording(transcript='please take banana split today')
        action = self.env.ref('connect_learning.action_learning_review_recording')
        self.start_tour(
            '/odoo/action-%s/%s' % (action.id, record.id),
            'connect_learning_span_picker_tour', login=self.env.ref('base.user_admin').login)
        record.invalidate_recordset()
        self.assertIn('[card number removed]', record.transcript)
