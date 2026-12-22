# -*- coding: utf-8 -*-
"""The voicemail card shows its length badge only when the message has a length."""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestVoicemailKanban(TransactionCase):

    def test_length_badge_tests_the_stored_seconds(self):
        view = self.env['ir.ui.view'].search([
            ('model', '=', 'connect.call'), ('type', '=', 'kanban'),
            ('arch_db', 'like', 'voicemail_duration_human')], limit=1)
        self.assertTrue(view)
        self.assertIn('record.voicemail_duration.raw_value', view.arch_db)
        self.assertNotIn('t-if="record.voicemail_duration_human.value"', view.arch_db)

    def test_zero_length_message_reads_as_no_length(self):
        call = self.env['connect.call'].create({'voicemail_duration': 0})
        self.assertEqual(call.voicemail_duration_human, '00:00')
        self.assertFalse(call.voicemail_duration)
