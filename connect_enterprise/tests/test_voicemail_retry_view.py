# -*- coding: utf-8 -*-
"""A failed voicemail transcription leaves a retry for the regular voicemail handler."""
from lxml import etree

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestVoicemailRetryView(TransactionCase):

    def _arch(self):
        view = self.env.ref('connect_pbx.voicemail_form')
        return etree.fromstring(
            self.env['connect.call'].with_user(self.env.ref('base.user_admin'))
            .get_view(view.id, 'form')['arch'])

    def test_retry_button_is_for_voicemail_handlers_and_shows_on_error(self):
        buttons = self._arch().xpath(
            "//button[@name='action_transcribe'][@string='Retry transcription']")
        self.assertEqual(len(buttons), 1)
        self.assertEqual(buttons[0].get('invisible'),
                         'not voicemail_url or not voicemail_transcription_error')

    def test_failure_label_is_consistent(self):
        view = self.env.ref('connect_enterprise.voicemail_connect_call_form')
        self.assertIn('string="Transcript failed"', view.arch_db)
        self.assertNotIn('Transcript Error', view.arch_db)
