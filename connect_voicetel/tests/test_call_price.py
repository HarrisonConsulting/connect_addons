# -*- coding: utf-8 -*-
from unittest.mock import patch

from odoo.tests import tagged

from .common import VoiceTelTestCommon


@tagged('post_install', '-at_install')
class TestCallPriceBatch(VoiceTelTestCommon):

    def test_calls_without_a_price_do_not_hold_the_batch(self):
        self.env['connect.settings'].sudo().set_param('voicetel_fetch_call_prices', True)
        calls = self.env['connect.call'].create([
            {'status': 'completed', 'voicetel_call_sid': 'CA%032d' % index}
            for index in range(51)])
        asked = []
        with patch.object(
                type(self.env['ir.cron']), '_commit_progress', autospec=True, return_value=60.0), patch.object(
                type(calls), '_voicetel_fetch_call_price', autospec=True,
                side_effect=lambda model, call, sid: asked.append(call.id) and False):
            calls.voicetel_fetch_call_prices_batch()
            calls.voicetel_fetch_call_prices_batch()
        self.assertTrue(set(calls.ids) <= set(asked))
