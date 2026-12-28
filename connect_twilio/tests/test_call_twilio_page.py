# -*- coding: utf-8 -*-
"""The call form shows its Twilio page and Twilio recordings only on a call
that used Twilio."""
from uuid import uuid4

from lxml import etree

from odoo.tests import TransactionCase, tagged
from odoo.tools.safe_eval import safe_eval

from .common import fixture_number

PAGE = "//page[@name='twilio']"
RECORDINGS = "//group[@name='twilio_recordings']"


@tagged('post_install', '-at_install')
class TestCallTwilioPage(TransactionCase):

    def setUp(self):
        super().setUp()
        self.account = 'AC' + uuid4().hex
        self.env['connect.settings'].sudo().set_param('account_sid', self.account)
        view = self.env.ref('connect.view_connect_call_form')
        self.arch = etree.fromstring(
            self.env['connect.call'].get_view(view.id, view_type='form')['arch'])

    def _call(self, call_sid=False, recorded=False):
        call = self.env['connect.call'].create({
            'caller': fixture_number(85), 'called': fixture_number(86),
            'status': 'completed', 'call_sid': call_sid})
        if recorded:
            self.env['connect.recording'].with_context(skip_transcription=True).create({'call': call.id})
        return call

    def _shown(self, call):
        """The Twilio nodes the form shows for `call`, read as the web client
        reads them."""
        values = {
            'twilio_root_sid': call.twilio_root_sid,
            'call_sid': call.call_sid,
            'recording_ids': call.recording_ids.ids,
        }
        return {xpath for xpath in (PAGE, RECORDINGS)
                if not safe_eval(self.arch.xpath(xpath)[0].get('invisible'), values)}

    def test_another_carriers_recorded_call_has_no_twilio_page(self):
        self.assertEqual(self._shown(self._call(recorded=True)), set())

    def test_an_older_twilio_call_shows_its_recordings(self):
        call = self._call(call_sid='CA' + uuid4().hex, recorded=True)
        self.assertEqual(self._shown(call), {PAGE, RECORDINGS})

    def test_an_older_twilio_call_without_recordings_has_no_twilio_page(self):
        self.assertEqual(self._shown(self._call(call_sid='CA' + uuid4().hex)), set())

    def test_a_twilio_call_shows_its_page(self):
        call = self._call()
        self.env['connect.channel'].create({
            'call': call.id, 'sid': 'CA' + uuid4().hex, 'twilio_account_sid': self.account,
            'caller': call.caller, 'called': call.called, 'status': 'completed'})
        self.assertEqual(self._shown(call), {PAGE, RECORDINGS})
