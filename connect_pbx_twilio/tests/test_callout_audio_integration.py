# -*- coding: utf-8 -*-
"""Tests for audio integration on connect.callout: prompt pre-caching and
max_concurrent_calls throttling.
"""

import importlib.util
from contextlib import contextmanager
from itertools import count
from unittest.mock import patch, MagicMock

from psycopg2.errors import UndefinedTable
from twilio.twiml.voice_response import VoiceResponse

from odoo.tests import TransactionCase, tagged
from odoo.tools import file_path, mute_logger

from odoo.addons.connect_pbx.models.audio import UtteranceConflict
from odoo.addons.connect_twilio.tests.campaign.test_callout_battle import admit_every_contact, save_steps_in_savepoints

SIDS = count(1)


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

    def setUp(self):
        super().setUp()
        save_steps_in_savepoints(self)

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

        def make_call(**kwargs):
            return MagicMock(sid=f'CA_CAP_{next(SIDS):03d}')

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

    def _contacts(self, campaign, count):
        return self.env['connect.callout_contact'].create([
            {'callout': campaign.id, 'phone_number': f'+155599901{i:02d}', 'dial_attempts': 1} for i in range(count)])

    def _dialled(self, client):
        return ['+' + call.kwargs['to'] for call in client.calls.create.call_args_list]

    @contextmanager
    def _unplayable(self, *audios, after=0, error=ValueError('the file is gone')):
        """AUDIOS do not play once they have played AFTER times."""
        play, left = type(self.env['connect.audio']).play_on, [after]

        def play_on(this, response, **kw):
            if this in audios:
                if not left[0]:
                    raise error
                left[0] -= 1
            return play(this, response, **kw)

        with patch.object(type(self.env['connect.audio']), 'play_on', play_on), \
                mute_logger('odoo.addons.connect_pbx.models.campaign_prompts',
                            'odoo.addons.connect_pbx_twilio.models.callout'):
            yield

    def _disclosure(self, campaign):
        """The stored audio of the AI disclosure."""
        self.env['connect.audio'].play_ai_disclosure(VoiceResponse(), campaign._ai_company())
        return self.env['connect.audio'].sudo().search(
            [('system_key', '=', 'system.ai_disclosure.%s' % campaign._ai_company().id)])

    def test_a_call_that_cannot_say_what_it_owes_is_not_placed(self):
        notice = self.env['connect.audio'].resolve_qa_recording_notice()
        for owed, values in (
                (self._disclosure(self._make_campaign()), {}), (notice, {}), (self.prompt, {}),
                (self.closing, {'message_audio_id': False, 'gather_input': False})):
            with self.subTest(owed=owed.name):
                campaign = self._make_campaign(**values)
                contact = self._contacts(campaign, 1)
                with self._mock_twilio() as client:
                    with self._unplayable(owed):
                        campaign.run()
                    client.calls.create.assert_not_called()
                    self.assertEqual((contact.status, contact.current_attempt, contact.call_sid), ('queued', 0, False))
                    self.assertIn('cannot be played', contact.error_message)
                    self.assertEqual(campaign.status, 'paused')
                    self.assertIn('cannot be played', campaign.pause_reason)
                    self.assertEqual(campaign.get_next_contact(), contact)
                    campaign.run()
                    client.calls.create.assert_called_once()
                self.assertEqual((campaign.status, campaign.pause_reason, contact.current_attempt),
                                 ('running', False, 1))
                self.assertFalse(contact.error_message)

    def test_a_held_contact_waits_for_the_next_sweep_and_nobody_is_dialled_twice(self):
        campaign = self._make_campaign(max_concurrent_calls=2)
        disclosure = self._disclosure(campaign)
        first, second = self._contacts(campaign, 2)
        with self._mock_twilio() as client:
            with self._unplayable(disclosure, after=1):
                campaign.run()
            self.assertEqual(self._dialled(client), [first.phone_number])
            self.assertEqual((second.current_attempt, campaign.status), (0, 'running'))
            self.env['connect.callout'].on_callout_status({'CallSid': first.call_sid, 'CallStatus': 'completed'})
            self.assertEqual(self._dialled(client), [first.phone_number, second.phone_number])
        self.assertEqual((first.current_attempt, second.current_attempt), (1, 1))

    def _report(self, contact, status):
        self.env['connect.callout'].on_callout_status({'CallSid': contact.call_sid, 'CallStatus': status})

    def test_a_contact_being_redialled_is_not_dialled_again(self):
        campaign = self._make_campaign(max_concurrent_calls=2)
        first, second, third = self._contacts(campaign, 3)
        first.dial_attempts = 5
        with self._mock_twilio() as client:
            campaign.run()
            for contact, status in ((first, 'busy'), (second, 'completed'), (third, 'completed')):
                self._report(contact, status)
            campaign.run()
            self.assertEqual(first.current_attempt, 2)
            self.assertIn(first, campaign._in_flight_contacts())
            campaign._dial_up_to_cap()
            self.assertEqual(self._dialled(client), [
                first.phone_number, second.phone_number, third.phone_number, first.phone_number])

    def test_a_call_that_fails_at_the_carrier_lets_the_next_contact_be_dialled(self):
        for ended in ('failed', 'canceled'):
            with self.subTest(ended=ended), self._mock_twilio() as client:
                campaign = self._make_campaign(max_concurrent_calls=1)
                first, second = self._contacts(campaign, 2)
                campaign.run()
                self._report(first, ended)
                self.assertEqual(self._dialled(client), [first.phone_number, second.phone_number])

    def test_a_contact_refused_or_silent_frees_its_line_when_the_call_ends(self):
        campaign = self._make_campaign(max_concurrent_calls=1)
        first, second = self._contacts(campaign, 2)
        with self._mock_twilio() as client:
            campaign.run()
            for status in ('blocked', 'not-validated'):
                first.status = status
                self.assertIn(first, campaign._in_flight_contacts())
            self._report(first, 'completed')
            self.assertEqual(self._dialled(client), [first.phone_number, second.phone_number])
        self.assertNotIn(first, campaign._in_flight_contacts())

    def test_run_after_the_repair_calls_only_the_contacts_still_due(self):
        campaign = self._make_campaign(max_concurrent_calls=1)
        disclosure = self._disclosure(campaign)
        first, second, third = self._contacts(campaign, 3)
        with self._mock_twilio() as client:
            campaign.run()
            with self._unplayable(disclosure):
                self._report(first, 'completed')
            self.assertEqual(campaign.status, 'paused')
            self.assertTrue(campaign.pause_reason)
            campaign.run()
            self._report(second, 'completed')
            self._report(third, 'completed')
            self.assertEqual(self._dialled(client), [first.phone_number, second.phone_number, third.phone_number])
        self.assertEqual((campaign.status, campaign.pause_reason), ('done', False))

    def test_a_pause_by_a_person_carries_no_reason(self):
        campaign = self._make_campaign()
        campaign.pause_reason = 'The recording notice cannot be played.'
        campaign.pause()
        self.assertEqual((campaign.status, campaign.pause_reason), ('paused', False))

    def test_a_text_the_carrier_cannot_read_holds_the_contact(self):
        campaign = self._make_campaign()
        contact = self._contacts(campaign, 1)
        self.prompt.static_text = 'Press 1\x0b to confirm'
        with self._mock_twilio() as client:
            campaign.run()
        client.calls.create.assert_not_called()
        self.assertEqual((contact.status, contact.current_attempt, campaign.status), ('queued', 0, 'paused'))

    def test_a_disclosure_is_always_readable_by_the_carrier(self):
        campaign = self._make_campaign()
        campaign._ai_company().connect_ai_disclosure_text = '{company} uses\x0b an AI voice.'
        self.assertIn('uses an AI voice.', campaign._ai_company()._connect_ai_disclosure())

    @mute_logger('odoo.sql_db')
    def test_a_database_error_while_preparing_the_audio_keeps_the_report(self):
        campaign = self._make_campaign(max_concurrent_calls=1)
        first, second = self._contacts(campaign, 2)
        with self._mock_twilio() as client:
            campaign.run()

            def broken(this, record=None):
                this.env.cr.execute('SELECT * FROM connect_audio_no_such_table')

            with patch.object(type(self.env['connect.audio']), 'render', broken), mute_logger(
                    'odoo.addons.connect_pbx.models.campaign_prompts', 'odoo.addons.connect_pbx_twilio.models.callout'):
                self._report(first, 'completed')
            self.assertEqual(self._dialled(client), [first.phone_number])
        self.assertEqual((first.status, second.status, second.current_attempt), ('completed', 'queued', 0))
        self.assertEqual(campaign.status, 'paused')

    def test_an_error_after_a_placed_call_keeps_that_call(self):
        campaign = self._make_campaign(max_concurrent_calls=2)
        first, second = self._contacts(campaign, 2)
        Callout = type(campaign)
        original = Callout.originate_call

        def originate_call(this, contact):
            if contact == second:
                this.env.cr.execute('SELECT * FROM connect_callout_no_such_table')
            return original(this, contact)

        with self._mock_twilio() as client:
            with patch.object(Callout, 'originate_call', originate_call), \
                    mute_logger('odoo.sql_db'):
                try:
                    campaign.run()
                except UndefinedTable:
                    pass
            self.assertTrue(first.in_call and first.call_sid)
            self.assertEqual((campaign.status, second.current_attempt), ('paused', 0))
            self.assertIn('could not go on', campaign.pause_reason)
            campaign.run()
            self._report(first, 'completed')
            self.assertEqual(self._dialled(client), [first.phone_number, second.phone_number])

    def test_a_recording_that_other_calls_keep_storing_pauses_the_campaign(self):
        recorded = self.env['connect.audio'].create({
            'name': 'Recorded', 'source': 'external_url', 'static_url': 'https://media.example.com/a.mp3',
            'state': 'reviewed'})
        self.assertFalse(recorded.static_text)
        campaign = self._make_campaign(message_audio_id=recorded.id)
        contact = self._contacts(campaign, 1)
        with self._mock_twilio() as client, self._unplayable(recorded, error=UtteranceConflict('stored meanwhile')), \
                patch('odoo.addons.connect.models.callout.callout.time.sleep') as waited, \
                mute_logger('odoo.addons.connect.models.callout.callout'):
            campaign.run()
        client.calls.create.assert_not_called()
        self.assertGreater(waited.call_count, 1)
        self.assertEqual((contact.status, contact.current_attempt, campaign.status), ('queued', 0, 'paused'))
        self.assertIn('Other work', campaign.pause_reason)

    def test_a_call_that_ended_without_a_report_frees_its_line(self):
        campaign = self._make_campaign(max_concurrent_calls=1)
        first, second = self._contacts(campaign, 2)
        with self._mock_twilio() as client:
            campaign.run()
            lookup = client.calls.return_value.fetch
            lookup.return_value.status = 'completed'
            campaign.pause()
            campaign.run()
            lookup.assert_not_called()
            self.env.flush_all()
            self.env.cr.execute("UPDATE connect_callout_contact SET write_date = write_date - interval '1 hour' "
                                "WHERE id = %s", [first.id])
            first.invalidate_recordset()
            for status, dialled in (('in-progress', 1), ('completed', 2)):
                lookup.return_value.status = status
                campaign.pause()
                campaign.run()
                self.assertEqual(len(self._dialled(client)), dialled, status)
            client.calls.assert_called_with(first.call_sid)
        self.assertEqual((first.status, first.in_call, second.in_call), ('completed', False, True))

    def test_the_upgrade_wakes_no_contact(self):
        campaign = self._make_campaign(status='paused')
        up, silent, ended, due = contacts = self._contacts(campaign, 4)
        contacts.dial_attempts = 3
        for contact, status in ((up, 'in-progress'), (silent, 'not-validated'), (ended, 'completed')):
            contact.write({'call_sid': 'CA_OLD_%d' % contact.id, 'status': status, 'current_attempt': 1})
        self.env.flush_all()
        script = file_path('connect/migrations/19.0.5.4.13/post-mark-calls-in-progress.py')
        spec = importlib.util.spec_from_file_location('mark_calls_in_progress', script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, '19.0.5.4.12')
        self.env.invalidate_all()
        self.assertEqual(contacts.filtered('in_call'), up)
        self.assertEqual((silent.status, silent.skip), ('not-validated', True))
        self.assertEqual(campaign.get_next_contact(), due)

    def test_an_empty_message_is_not_a_message(self):
        campaign = self._make_campaign()
        contact = self._contacts(campaign, 1)
        self.prompt.write({'static_text': '{caller_id_number}', 'is_dynamic': True,
                           'model_id': self.env['ir.model']._get_id('connect.callout')})
        with self._mock_twilio() as client, mute_logger('odoo.addons.connect_pbx.models.campaign_prompts'):
            campaign.run()
        client.calls.create.assert_not_called()
        self.assertFalse(contact.current_attempt)

    def test_a_connected_contact_hears_the_closing_spoken(self):
        campaign = self._make_campaign(gather_input=True)
        contact = self._contacts(campaign, 1)
        contact.call_sid = 'CA_CONNECTED'
        with self._unplayable(self.closing):
            answer = str(self.env['connect.callout'].on_callout_action({'CallSid': 'CA_CONNECTED', 'Digits': '1'}))
        self.assertLess(answer.index('Thanks'), answer.index('<Hangup'))

    def test_the_contact_hears_the_message_and_the_closing(self):
        spoken = str(self._make_campaign(gather_input=False).render())
        self.assertLess(spoken.index('Press 1 to confirm'), spoken.index('Thanks'))
        self.assertLess(spoken.index('Thanks'), spoken.index('<Hangup'))
        asked = str(self._make_campaign(gather_input=True).render())
        self.assertRegex(asked, '<Gather.*Press 1 to confirm.*</Gather>')
