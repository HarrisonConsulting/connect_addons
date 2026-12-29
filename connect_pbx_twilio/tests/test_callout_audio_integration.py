# -*- coding: utf-8 -*-
"""Tests for audio integration on connect.callout: prompt pre-caching and
max_concurrent_calls throttling.
"""

from contextlib import contextmanager
from unittest.mock import patch, MagicMock
from xml.sax.saxutils import escape

from odoo.tests import TransactionCase, tagged

from odoo.addons.connect_pbx.models.audio import UtteranceConflict
from odoo.addons.connect_twilio.tests.campaign.test_callout_battle import admit_every_contact


def _mock_get_param(key, default=None):
    return {
        'api_url': 'https://test.example.com/',
        'auth_token': 'test_auth_token',
    }.get(key, default)


@tagged('post_install', '-at_install')
class TestCalloutAudioIntegration(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.callerid = cls.env['connect.twilio.outgoing_callerid'].create({
            'friendly_name': 'Audio Test CID',
            'number': '+15005550006',
            'callerid_type': 'number',
            'is_default': True,
        })
        cls.prompt = cls.env['connect.audio'].create({
            'name': 'Callout Prompt',
            'source': 'twilio_tts',
            'static_text': 'Press 1 to confirm',
            'state': 'reviewed',
        })
        cls.closing = cls.env['connect.audio'].create({
            'name': 'Callout Closing',
            'source': 'twilio_tts',
            'static_text': 'Thanks',
            'state': 'reviewed',
        })

    def _make_campaign(self, **kw):
        vals = {
            'name': 'Audio Integration Test',
            'outgoing_callerid': self.callerid.id,
            'message_audio_id': self.prompt.id,
            'closing_audio_id': self.closing.id,
            'gather_digits': 1,
            'gather_timeout': 5,
            'max_concurrent_calls': 2,
        }
        vals.update(kw)
        return self.env['connect.callout'].create(vals)

    @contextmanager
    def _mock_twilio(self):
        client = MagicMock()
        counter = [0]

        def make_call(**kwargs):
            counter[0] += 1
            return MagicMock(sid=f'CA_CAP_{counter[0]:03d}')

        client.calls.create.side_effect = make_call
        with patch.object(
            type(self.env['connect.settings']),
            'get_client',
            return_value=client,
        ), patch.object(
            type(self.env['connect.settings']),
            'get_param',
            side_effect=_mock_get_param,
        ), admit_every_contact(self.env):
            yield client

    def test_ensure_prompts_cached_invokes_render_on_each_audio(self):
        camp = self._make_campaign()
        with patch.object(
            type(self.env['connect.audio']), 'render'
        ) as render_mock:
            camp._ensure_prompts_cached()
        # Two set audios: message_audio_id + closing_audio_id.
        self.assertEqual(render_mock.call_count, 2)

    def test_ensure_prompts_cached_swallows_render_exceptions(self):
        camp = self._make_campaign()
        with patch.object(
            type(self.env['connect.audio']),
            'render',
            side_effect=RuntimeError('boom'),
        ):
            # Per callout.py policy: a render failure must not raise here.
            camp._ensure_prompts_cached()

    def test_dial_up_to_cap_respects_max_concurrent_calls(self):
        camp = self._make_campaign(max_concurrent_calls=2)
        for i in range(5):
            self.env['connect.callout_contact'].create({
                'callout': camp.id,
                'phone_number': f'+155599900{i:02d}',
                'dial_attempts': 1,
            })
        with self._mock_twilio() as client:
            camp.run()
        self.assertLessEqual(
            client.calls.create.call_count, 2,
            'First sweep must not exceed max_concurrent_calls.')

    def test_a_campaign_audio_another_call_is_storing_is_said(self):
        """The sweep may have placed calls, so it does not start over."""
        campaign = self._make_campaign()
        notice = self.env['connect.audio'].sudo().resolve_qa_recording_notice()
        with patch.object(type(notice), 'play_on', side_effect=UtteranceConflict('stored meanwhile')):
            spoken = str(campaign.render())
        for text in (campaign._ai_company()._connect_ai_disclosure(), notice.static_text,
                     self.prompt.static_text, self.closing.static_text):
            self.assertIn(escape(text), spoken)

    def test_the_contact_hears_the_message_and_the_closing(self):
        spoken = str(self._make_campaign(gather_input=False).render())
        self.assertLess(spoken.index('Press 1 to confirm'), spoken.index('Thanks'))
        self.assertLess(spoken.index('Thanks'), spoken.index('<Hangup'))
        asked = str(self._make_campaign(gather_input=True).render())
        self.assertRegex(asked, '<Gather.*Press 1 to confirm.*</Gather>')
