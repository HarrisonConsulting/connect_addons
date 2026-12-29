# -*- coding: utf-8 -*-

from unittest.mock import patch, MagicMock
from odoo.tests import TransactionCase, tagged

from .test_callout_battle import save_steps_in_savepoints


@tagged('post_install', '-at_install')
class TestCallout(TransactionCase):
    """Tests for the connect.callout model."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.callerid = cls.env['connect.twilio.outgoing_callerid'].create({
            'friendly_name': 'Test CallerID',
            'number': '+15551234567',
            'callerid_type': 'number',
            'is_default': True,
        })
        Audio = cls.env['connect.audio']
        cls.prompt_audio = Audio.create({
            'name': 'Test prompt',
            'source': 'twilio_tts',
            'static_text': 'Hello, press 1 to confirm. Timeout: {gather_timeout}',
            'state': 'reviewed',
        })
        cls.closing_audio = Audio.create({
            'name': 'Test closing',
            'source': 'twilio_tts',
            'static_text': 'Thank you!',
            'state': 'reviewed',
        })
        cls.callout = cls.env['connect.callout'].create({
            'name': 'Test Campaign',
            'dial_timeout': 25,
            'outgoing_callerid': cls.callerid.id,
            'message_audio_id': cls.prompt_audio.id,
            'closing_audio_id': cls.closing_audio.id,
            'gather_input': True,
            'gather_input_type': 'dtmf',
            'gather_digits': 1,
            'gather_timeout': 5,
        })
        cls.contact1 = cls.env['connect.callout_contact'].create({
            'callout': cls.callout.id,
            'phone_number': '+15559990001',
            'dial_attempts': 2,
        })
        cls.contact2 = cls.env['connect.callout_contact'].create({
            'callout': cls.callout.id,
            'phone_number': '+15559990002',
            'dial_attempts': 1,
        })

    def setUp(self):
        super().setUp()
        save_steps_in_savepoints(self)

    def test_campaign_creation_defaults(self):
        """Test that a callout campaign is created with correct defaults."""
        callout = self.env['connect.callout'].create({'name': 'Defaults Test'})
        self.assertEqual(callout.status, 'draft')
        self.assertEqual(callout.dial_timeout, 30)
        self.assertEqual(callout.gather_input_type, 'dtmf')
        self.assertEqual(callout.gather_digits, 1)
        self.assertEqual(callout.gather_timeout, 5)
        self.assertTrue(callout.active)

    def test_webhook_signature_uses_shared_fail_closed_validator(self):
        """Callout delegates signature checking to connect.settings, the one
        place a Twilio webhook is validated."""
        from odoo.addons.connect_twilio.controllers.campaign_webhooks import (
            ConnectCalloutController,
        )

        payload = {'CallSid': 'CA_test'}
        fake_request = MagicMock()
        fake_request.httprequest.form.to_dict.return_value = payload
        settings = fake_request.env.__getitem__.return_value.sudo.return_value

        with patch(
            'odoo.addons.connect_twilio.controllers.campaign_webhooks.request',
            fake_request,
        ):
            settings._validate_twilio_request.return_value = True
            self.assertTrue(ConnectCalloutController.check_signature(dict(payload, callout='7')))

        settings._validate_twilio_request.assert_called_once_with(
            fake_request.httprequest,
            payload,
        )

    def test_run_sets_running_status(self):
        """Test that run() transitions status to 'running' and originates a call."""
        with patch.object(type(self.callout), 'originate_call') as mock_originate:
            self.callout.run()
            self.assertEqual(self.callout.status, 'running')
            mock_originate.assert_called_once()

    def test_run_with_no_contacts_sets_done(self):
        """Test that run() sets status to 'done' when no contacts are available."""
        callout = self.env['connect.callout'].create({'name': 'Empty Campaign'})
        callout.run()
        self.assertEqual(callout.status, 'done')

    def test_pause(self):
        """Test that pause() sets status to 'paused'."""
        self.callout.status = 'running'
        self.callout.pause()
        self.assertEqual(self.callout.status, 'paused')

    def test_reset(self):
        """Test that reset() returns campaign and contacts to initial state."""
        self.callout.status = 'running'
        self.contact1.write({
            'current_attempt': 2,
            'status': 'completed',
            'choice_digits': '1',
            'error_message': 'some error',
            'call_duration': 120,
            'skip': True,
        })
        self.env['connect.callout_log'].create({
            'callout': self.callout.id,
            'message': 'test log',
        })
        self.callout.reset()
        self.assertEqual(self.callout.status, 'draft')
        self.assertEqual(self.contact1.current_attempt, 0)
        self.assertEqual(self.contact1.status, 'queued')
        self.assertEqual(self.contact1.choice_digits, '')
        self.assertEqual(self.contact1.error_message, '')
        self.assertEqual(self.contact1.call_duration, 0)
        self.assertFalse(self.contact1.skip)
        self.assertFalse(self.callout.logs)

    def test_cancel(self):
        """Test that cancel() sets campaign to 'cancelled' and queued contacts to 'canceled'."""
        self.contact1.status = 'queued'
        self.contact2.status = 'completed'
        self.callout.cancel()
        self.assertEqual(self.callout.status, 'cancelled')
        self.assertEqual(self.contact1.status, 'canceled')
        # Already completed contact should remain completed
        self.assertEqual(self.contact2.status, 'completed')

    def test_get_next_contact_skips_completed(self):
        """Test that get_next_contact() skips contacts with 'completed' status."""
        self.contact1.status = 'completed'
        self.contact2.status = 'queued'
        self.contact2.current_attempt = 0
        next_contact = self.callout.get_next_contact()
        self.assertEqual(next_contact, self.contact2)

    def test_get_next_contact_skips_skipped(self):
        """Test that get_next_contact() skips contacts with skip=True."""
        self.contact1.skip = True
        self.contact2.status = 'queued'
        self.contact2.current_attempt = 0
        next_contact = self.callout.get_next_contact()
        self.assertEqual(next_contact, self.contact2)

    def test_get_next_contact_respects_dial_attempts(self):
        """Test that get_next_contact() skips contacts that exhausted dial_attempts."""
        self.contact1.current_attempt = 2  # matches dial_attempts=2
        self.contact2.current_attempt = 0
        next_contact = self.callout.get_next_contact()
        self.assertEqual(next_contact, self.contact2)

    def test_get_next_contact_returns_empty_when_all_done(self):
        """With every contact called there is no next one, and the campaign ends."""
        self.contact1.status = 'completed'
        self.contact2.status = 'completed'
        self.assertFalse(self.callout.get_next_contact())
        with patch.object(type(self.callout), 'originate_call') as originate:
            self.callout.run()
        originate.assert_not_called()
        self.assertEqual(self.callout.status, 'done')

    def test_render_returns_voice_response(self):
        """Test that render() returns a VoiceResponse with a Gather element."""
        with patch.object(type(self.env['connect.settings']), 'get_param', return_value='https://example.com/'):
            response = self.callout.render()
        xml_str = str(response)
        self.assertIn('<Gather', xml_str)
        self.assertIn('numDigits="1"', xml_str)

    def test_render_announcement_mode_skips_gather(self):
        """Non-gather callouts render inline Play + Hangup without a Gather.

        Gating on gather_input avoids a gather_timeout tail of silence
        after the announcement finishes — and stops the action webhook
        from firing for a call that has nothing to respond to.
        """
        announce = self.env['connect.callout'].create({
            'name': 'Announcement Campaign',
            'dial_timeout': 25,
            'outgoing_callerid': self.callerid.id,
            'message_audio_id': self.prompt_audio.id,
            'closing_audio_id': self.closing_audio.id,
            'gather_input': False,
        })
        with patch.object(type(self.env['connect.settings']),
                          'get_param', return_value='https://example.com/'):
            response = announce.render()
        xml_str = str(response)
        self.assertNotIn('<Gather', xml_str)
        self.assertIn('<Hangup', xml_str)

    def test_create_log_message(self):
        """Test that create_log_message() creates a log entry for the callout."""
        self.callout.sudo().create_log_message('Test log entry')
        log = self.env['connect.callout_log'].search([
            ('callout', '=', self.callout.id),
            ('message', '=', 'Test log entry'),
        ])
        self.assertTrue(log)

    def test_create_log_message_posts_to_chatter(self):
        """Test that create_log_message() posts to the target model's chatter when log_model/log_res_id are set."""
        partner = self.env['res.partner'].create({'name': 'Log Target'})
        self.callout.write({
            'log_model': 'res.partner',
            'log_res_id': partner.id,
        })
        self.callout.sudo().create_log_message('Chatter test')
        messages = self.env['mail.message'].search([
            ('res_id', '=', partner.id),
            ('model', '=', 'res.partner'),
            ('body', 'like', 'Chatter test'),
        ])
        self.assertTrue(messages)

    def test_on_callout_status_updates_contact(self):
        """Test on_callout_status() updates contact status from Twilio callback params."""
        self.contact1.call_sid = 'CA_TEST_SID_001'
        self.contact1.status = 'in-progress'
        self.callout.status = 'running'

        with patch.object(type(self.callout), 'originate_call'):
            with patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
                result = self.env['connect.callout'].on_callout_status({
                    'CallSid': 'CA_TEST_SID_001',
                    'CallStatus': 'completed',
                    'CallDuration': '45',
                })
        self.assertTrue(result)
        self.assertEqual(self.contact1.status, 'completed')
        self.assertEqual(self.contact1.call_duration, 45)

    def test_on_callout_status_preserves_not_validated(self):
        """Test on_callout_status() preserves 'not-validated' status even when Twilio sends a different status."""
        self.contact1.call_sid = 'CA_TEST_SID_NV'
        self.contact1.status = 'not-validated'
        self.callout.status = 'running'

        with patch.object(type(self.callout), 'originate_call'):
            with patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
                self.env['connect.callout'].on_callout_status({
                    'CallSid': 'CA_TEST_SID_NV',
                    'CallStatus': 'completed',
                })
        self.assertEqual(self.contact1.status, 'not-validated')

    def test_on_callout_status_missing_contact_returns_false(self):
        """Test on_callout_status() returns False when contact not found by CallSid."""
        with patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
            result = self.env['connect.callout'].on_callout_status({
                'CallSid': 'CA_NONEXISTENT',
                'CallStatus': 'completed',
            })
        self.assertFalse(result)

    def test_on_callout_status_triggers_next_contact(self):
        """Test on_callout_status() calls originate_call for next contact when current completes."""
        self.contact1.call_sid = 'CA_TEST_NEXT'
        self.contact1.status = 'in-progress'
        self.contact2.status = 'queued'
        self.contact2.current_attempt = 0
        self.callout.status = 'running'

        with patch.object(type(self.callout), 'originate_call') as mock_originate:
            with patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
                self.env['connect.callout'].on_callout_status({
                    'CallSid': 'CA_TEST_NEXT',
                    'CallStatus': 'completed',
                })
        mock_originate.assert_called_once()

    def test_on_callout_action_records_digits(self):
        """Test on_callout_action() records the choice digits on the contact."""
        self.contact1.call_sid = 'CA_ACTION_001'
        self.callout.status = 'running'

        with patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
            response = self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_ACTION_001',
                'Digits': '1',
            })
        self.assertEqual(self.contact1.choice_digits, '1')
        xml_str = str(response)
        self.assertIn('Thank you', xml_str)

    def test_on_callout_action_stop_choice(self):
        """Test on_callout_action() stops the campaign when a stop choice is pressed."""
        self.env['connect.callout_choice'].create({
            'callout': self.callout.id,
            'choice_digits': '9',
            'stop': True,
        })
        self.contact1.call_sid = 'CA_STOP_001'
        self.callout.status = 'running'

        with patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
            self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_STOP_001',
                'Digits': '9',
            })
        self.assertEqual(self.callout.status, 'done')

    def test_on_callout_action_skip_choice(self):
        """Test on_callout_action() marks the contact as skipped when a skip choice is pressed."""
        self.env['connect.callout_choice'].create({
            'callout': self.callout.id,
            'choice_digits': '0',
            'skip': True,
        })
        self.contact1.call_sid = 'CA_SKIP_001'

        with patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
            self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_SKIP_001',
                'Digits': '0',
            })
        self.assertTrue(self.contact1.skip)

    def test_on_callout_action_no_contact_returns_hangup(self):
        """Test on_callout_action() returns error + hangup when contact is not found."""
        response = self.env['connect.callout'].on_callout_action({
            'CallSid': 'CA_NONEXISTENT',
            'Digits': '1',
        })
        xml_str = str(response)
        self.assertIn('<Hangup', xml_str)

    def test_on_callout_action_validate_answer_no_digits(self):
        """Test on_callout_action() sets 'not-validated' when no digits and validate_answer is True."""
        self.contact1.call_sid = 'CA_VALIDATE_001'
        self.contact1.validate_answer = True
        self.contact1.status = 'in-progress'

        with patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
            self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_VALIDATE_001',
                'Digits': '',
            })
        self.assertEqual(self.contact1.status, 'not-validated')

    def test_on_callout_action_validate_answer_with_digits(self):
        """Test on_callout_action() sets 'received-input' when digits provided and was 'not-validated'."""
        self.contact1.call_sid = 'CA_VALIDATE_002'
        self.contact1.validate_answer = True
        self.contact1.status = 'not-validated'

        with patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
            self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_VALIDATE_002',
                'Digits': '5',
            })
        self.assertEqual(self.contact1.status, 'received-input')

    def test_on_callout_action_choice_with_twiml(self):
        """Test on_callout_action() delegates to a linked TwiML when a choice has one."""
        twiml = self.env['connect.twilio.twiml'].with_context(install_mode=True).create({
            'name': 'Test TwiML',
        })
        self.env['connect.callout_choice'].create({
            'callout': self.callout.id,
            'choice_digits': '3',
            'twiml': twiml.id,
        })
        self.contact1.call_sid = 'CA_TWIML_001'

        mock_response = MagicMock()
        with patch.object(type(twiml), 'render', return_value=mock_response) as mock_render:
            result = self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_TWIML_001',
                'Digits': '3',
            })
        mock_render.assert_called_once()
        self.assertEqual(result, mock_response)

    def test_campaign_auto_completes(self):
        """Test that the campaign auto-completes when get_next_contact finds no more contacts."""
        self.contact1.status = 'completed'
        self.contact2.status = 'completed'
        self.callout.status = 'running'

        with patch.object(type(self.callout), 'originate_call'):
            with patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
                self.env['connect.callout'].on_callout_status({
                    'CallSid': 'CA_FAKE',
                    'CallStatus': 'completed',
                })
        # on_callout_status won't find the contact, returns False
        # But let's test via run() which is cleaner
        self.callout.status = 'running'
        self.contact1.status = 'completed'
        self.contact2.status = 'completed'
        self.callout.run()
        self.assertEqual(self.callout.status, 'done')
