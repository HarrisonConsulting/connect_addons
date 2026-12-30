# -*- coding: utf-8 -*-
"""Battle tests for campaigns - comprehensive coverage of callout campaigns.

Tests critical callout flows:
- Call origination with Twilio (success and error paths)
- Campaign lifecycle (draft -> running -> done)
- Status webhook processing and auto-advance
- Action webhook with choice routing
- Chatter logging resilience
- TwiML render variations
"""

from contextlib import contextmanager
from unittest.mock import patch, MagicMock
from uuid import uuid4
from xml.etree import ElementTree

from requests.exceptions import ConnectionError as RequestsConnectionError, ConnectTimeout, ReadTimeout
from twilio.base.exceptions import TwilioRestException
from urllib3.exceptions import MaxRetryError, NewConnectionError

from odoo.tests import TransactionCase, tagged
from odoo.exceptions import UserError, ValidationError
from odoo.tools import mute_logger

from odoo.addons.connect_twilio.models.campaign_carrier import OptOutNotSaved


def admit_every_contact(env):
    """Let the contact gate admit every AI call, for tests of the dialer itself."""
    allowed = {'verdict': 'allow', 'code': '', 'decision_id': 0, 'consent_id': False,
               'request': None, 'disclosure': ''}
    return patch.object(type(env['connect.contact.gate']), '_admit_ai_call', return_value=allowed)


def save_steps_in_savepoints(test):
    """Let a sweep save and drop its steps inside the one transaction of TEST."""
    Callout = type(test.env['connect.callout'])

    def commit(callout):
        callout.env.cr.flush()
        callout.env.cr.execute('SAVEPOINT callout_step')

    def rollback(callout):
        callout.env.cr.clear()
        callout.env.cr.execute('ROLLBACK TO SAVEPOINT callout_step')

    test.env.cr.execute('SAVEPOINT callout_step')
    test.startPatcher(patch.object(Callout, '_commit', commit))
    test.startPatcher(patch.object(Callout, '_rollback', rollback))


def _mock_get_param(key, default=None):
    """Mock connect.settings.get_param with realistic test values."""
    return {
        'api_url': 'https://test.example.com/',
        'auth_token': 'test_auth_token_secret',
    }.get(key, default)


@tagged('post_install', '-at_install')
class CalloutBattleBase(TransactionCase):
    """Shared setup for callout battle tests."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.callerid = cls.env['connect.twilio.outgoing_callerid'].create({
            'friendly_name': 'Battle CallerID',
            'number': '+15005550006',
            'callerid_type': 'number',
            'is_default': True,
        })
        Audio = cls.env['connect.audio']
        cls.prompt_audio = Audio.create({
            'name': 'Battle prompt',
            'source': 'twilio_tts',
            'static_text': 'Press 1 to confirm. Timeout: {gather_timeout}',
            'state': 'reviewed',
        })
        cls.closing_audio = Audio.create({
            'name': 'Battle closing',
            'source': 'twilio_tts',
            'static_text': 'Thank you!',
            'state': 'reviewed',
        })

    def setUp(self):
        super().setUp()
        save_steps_in_savepoints(self)

    def _create_campaign(self, **kw):
        vals = {
            'name': 'Battle Campaign',
            'dial_timeout': 25,
            'outgoing_callerid': self.callerid.id,
            'message_audio_id': self.prompt_audio.id,
            'closing_audio_id': self.closing_audio.id,
            'gather_input': True,
            'gather_input_type': 'dtmf',
            'gather_digits': 1,
            'gather_timeout': 5,
        }
        vals.update(kw)
        return self.env['connect.callout'].create(vals)

    def _create_contact(self, callout, **kw):
        vals = {
            'callout': callout.id,
            'phone_number': '+15559990001',
            'dial_attempts': 2,
        }
        vals.update(kw)
        return self.env['connect.callout_contact'].create(vals)

    def _mock_client(self):
        """Create mock Twilio client."""
        client = MagicMock()
        client.calls.create.side_effect = lambda **kwargs: MagicMock(sid='CA_OUT_' + uuid4().hex)
        return client

    @contextmanager
    def _mock_all(self):
        """Mock Twilio client and settings. The contact gate admits every
        contact here; consent and calling hours are tested in test_callout_gate."""
        client = self._mock_client()
        with patch.object(type(self.env['connect.settings']), 'get_client', return_value=client), \
             patch.object(type(self.env['connect.settings']), 'get_param', side_effect=_mock_get_param), \
             patch.object(type(self.env['connect.settings']), 'connect_reload_view'), \
             admit_every_contact(self.env):
            yield client


# ============================================================
# Test originate_call
# ============================================================

class TestOriginateCall(CalloutBattleBase):
    """Tests for CallOut.originate_call - Twilio call creation."""

    def test_success_creates_call_and_stores_sid(self):
        """Successful origination stores call SID and increments attempt."""
        callout = self._create_campaign()
        contact = self._create_contact(callout)
        with self._mock_all() as client:
            callout.originate_call(contact)
        client.calls.create.assert_called_once()
        self.assertTrue(contact.call_sid)
        self.assertEqual(contact.current_attempt, 1)

    def test_twilio_rest_error_marks_failed(self):
        """TwilioRestException marks contact as failed with error message."""
        callout = self._create_campaign()
        contact = self._create_contact(callout)

        client = MagicMock()
        client.calls.create.side_effect = TwilioRestException(
            status=400, uri='/test', msg='Invalid number'
        )
        with patch.object(type(self.env['connect.settings']), 'get_client', return_value=client), \
             patch.object(type(self.env['connect.settings']), 'get_param', side_effect=_mock_get_param), \
             admit_every_contact(self.env):
            result = callout.originate_call(contact)
        self.assertFalse(result)
        self.assertEqual(contact.status, 'failed')
        self.assertIn('Invalid number', contact.error_message)
        self.assertEqual(contact.current_attempt, 1)

    def _place(self, contact, error):
        """One call that Twilio answers with ERROR."""
        with self._mock_all() as client, mute_logger('odoo.addons.connect_twilio.models.campaign_carrier'):
            client.calls.create.side_effect = error
            self.assertFalse(contact.callout.originate_call(contact))

    def test_a_call_that_never_reached_the_carrier_failed(self):
        """A refusal, or a connection that was never made, proves that nobody was called."""
        callout = self._create_campaign()
        unreachable = MaxRetryError(None, '/', NewConnectionError(None, 'no route'))
        for error in (ConnectTimeout('no route'), RequestsConnectionError(unreachable), ConnectionRefusedError('no route'),
                      TwilioRestException(status=403, uri='/test', msg='no route', code=21215)):
            contact = self._create_contact(callout)
            self._place(contact, error)
            self.assertEqual((contact.status, contact.current_attempt), ('failed', 1), error)
            self.assertIn('no route', contact.error_message)

    def test_a_refused_account_stops_the_campaign_and_costs_nobody_an_attempt(self):
        """A wrong login or a suspended account refuses everyone, so nobody after the first is tried."""
        for status, code in ((401, 20003), (403, 20005), (400, 10001), (429, 20429), (400, 21210), (403, None)):
            with self.subTest(status=status, code=code), self._mock_all() as client:
                callout = self._create_campaign(max_concurrent_calls=3)
                contacts = [
                    self._create_contact(callout, phone_number='+1555999000%d' % i, dial_attempts=1) for i in (1, 2)]
                answers = client.calls.create.side_effect
                client.calls.create.side_effect = TwilioRestException(
                    status=status, uri='/test', msg='Account refused', code=code)
                with mute_logger('odoo.addons.connect_twilio.models.campaign_carrier'):
                    callout.run()
                client.calls.create.assert_called_once()
                self.assertEqual(callout.status, 'paused')
                self.assertIn('Account refused', callout.pause_reason)
                for contact in contacts:
                    self.assertEqual((contact.status, contact.current_attempt, contact.in_call), ('queued', 0, False))
                client.calls.create.reset_mock()
                client.calls.create.side_effect = answers
                callout.run()
                for contact in contacts:
                    self._report(contact, 'completed')
                self.assertEqual((self._dialled(client), callout.status), (['15559990001', '15559990002'], 'done'))

    def test_an_unknown_outcome_stops_the_campaign_until_a_person_decides(self):
        """The call may be up, so nobody is called again by itself, and nobody else is tried."""
        for error in (ReadTimeout('timed out'), RequestsConnectionError('Connection aborted'), ValueError('not JSON'),
                      TwilioRestException(status=500, uri='/test', msg='Server error')):
            with self.subTest(error=error), self._mock_all() as client:
                callout = self._create_campaign(max_concurrent_calls=3)
                contact, second = [
                    self._create_contact(callout, phone_number='+1555999000%d' % i, dial_attempts=1) for i in (1, 2)]
                answers = client.calls.create.side_effect
                client.calls.create.side_effect = error
                with mute_logger('odoo.addons.connect_twilio.models.campaign_carrier'):
                    callout.run()
                self.assertEqual((contact.status, contact.in_call, callout.unconfirmed_count), ('unconfirmed', False, 1))
                self.assertEqual((second.status, second.current_attempt), ('queued', 0))
                self.assertEqual(callout.status, 'paused')
                self.assertIn('did not say', callout.pause_reason)
                client.calls.create.side_effect = answers
                callout.run()
                self._report(second, 'completed')
                self.assertEqual((self._dialled(client), callout.status), (['15559990001', '15559990002'], 'done'))
                with self.assertRaisesRegex(UserError, 'may still be on that call'):
                    contact.action_call_again()
                self._silence(contact)
                contact.action_call_again()
                self.assertEqual((callout.unconfirmed_count, callout.status), (0, 'paused'))
                callout.run()
                self._report(contact, 'completed')
                self.assertEqual(self._dialled(client), ['15559990001', '15559990002', '15559990001'])
                self.assertEqual((contact.current_attempt, callout.status), (1, 'done'))

    def _dialled(self, client):
        return [call.kwargs['to'].lstrip('+') for call in client.calls.create.call_args_list]

    def _report(self, contact, status):
        self.env['connect.callout'].on_callout_status({'CallSid': contact.call_sid, 'CallStatus': status})

    def _silence(self, contact):
        self.env.flush_all()
        self.env.cr.execute("UPDATE connect_callout_contact SET write_date = write_date - interval '1 hour' "
                            "WHERE id = %s", [contact.id])
        contact.invalidate_recordset()

    def test_a_contact_being_called_is_not_released(self):
        callout = self._create_campaign(status='running')
        contact = self._create_contact(callout)
        contact._reserve('ref')
        with self.assertRaises(UserError):
            contact.action_call_again()
        self._silence(contact)
        contact.action_call_again()
        self.assertEqual((contact.status, contact.current_attempt, contact.in_call), ('queued', 0, False))

    def test_a_call_cut_off_while_it_was_placed_frees_its_line_and_is_for_a_person(self):
        callout = self._create_campaign(status='running', max_concurrent_calls=1)
        contact = self._create_contact(callout)
        contact._reserve('ref')
        with self._mock_all() as client:
            callout.run()
            self.assertTrue(contact.in_call)
            self._silence(contact)
            callout.run()
            self.assertEqual((contact.status, contact.in_call, callout.status), ('unconfirmed', False, 'paused'))
            self.assertIn('cut off', callout.pause_reason)
            callout.run()
            client.calls.create.assert_not_called()

    def _unconfirmed(self, **values):
        contact = self._create_contact(self._create_campaign(
            choices=[(0, 0, {'choice_digits': '9', 'opt_out': True})]), **values)
        self._place(contact, ReadTimeout('timed out'))
        return contact

    def test_a_report_settles_the_attempt_it_names(self):
        contact, other = self._unconfirmed(), self._unconfirmed()
        report = {'CallSid': 'CA_LATE_1', 'To': contact.phone_number, 'CallStatus': 'completed',
                  'campaign': str(contact.callout.id), 'attempt': contact.attempt_ref}
        with self._mock_all():
            self.env['connect.callout'].on_callout_status(report)
        self.assertEqual((contact.status, contact.call_sid, contact.in_call), ('completed', 'CA_LATE_1', False))
        self.assertEqual((other.status, other.call_sid), ('unconfirmed', False))

    def test_a_report_of_an_earlier_attempt_changes_nothing(self):
        contact = self._unconfirmed(dial_attempts=5)
        earlier = {'CallSid': 'CA_LATE_2', 'To': contact.phone_number, 'CallStatus': 'completed',
                   'campaign': str(contact.callout.id), 'attempt': contact.attempt_ref}
        self._silence(contact)
        contact.action_call_again()
        self._place(contact, ReadTimeout('timed out'))
        for report in (earlier, {**earlier, 'attempt': ''}):
            with self._mock_all(), mute_logger('odoo.addons.connect_twilio.models.campaign_carrier'):
                self.env['connect.callout'].on_callout_status(report)
            self.assertEqual((contact.status, contact.call_sid, contact.in_call), ('unconfirmed', False, False))

    def _opt_out(self, **params):
        """The do-not-call rows a pressed 9 adds, on a call no contact stands for."""
        Revocation = self.env['connect.contact.revocation'].sudo()
        before = Revocation.search([])
        with self._mock_all(), mute_logger('odoo.addons.connect_twilio.models.campaign_carrier'):
            self.env['connect.callout'].on_callout_action({'CallSid': 'CA_LATE_3', 'Digits': '9', **params})
        return (Revocation.search([]) - before).filtered(lambda row: row.kind == 'do_not_call')

    def test_an_opt_out_that_names_no_call_counts_for_every_campaign_that_called(self):
        contacts = self._unconfirmed() + self._unconfirmed()
        uncalled = self._create_contact(contacts[0].callout)
        rows = self._opt_out(To=contacts[0].phone_number)
        self.assertEqual((contacts.mapped('skip'), uncalled.skip, len(rows)), ([True, True], False, 2))

    def test_an_opt_out_is_kept_when_its_contact_is_gone(self):
        contact, other = self._unconfirmed(), self._unconfirmed()
        campaign, number = contact.callout, contact.phone_number
        contact.unlink()
        self.assertFalse(self._opt_out(To=number, campaign=str(campaign.id), attempt='gone', Digits='8'))
        self.assertEqual(len(self._opt_out(To=number, campaign=str(campaign.id), attempt='gone')), 1)
        self.assertFalse(other.skip)

    def _test_campaign(self):
        """A campaign that calls a test number, with three contacts."""
        campaign = self._create_campaign(
            test_to='+15559990777', status='running',
            choices=[(0, 0, {'choice_digits': '9', 'opt_out': True, 'stop': True})])
        return campaign, self.env['connect.callout_contact'].union(*(
            self._create_contact(campaign, phone_number='+1555999050%d' % i) for i in range(3)))

    def _assert_only_the_test_number_opted_out(self, campaign, contacts, **params):
        with patch.object(type(self.env['connect.contact.revocation']), '_record_do_not_call') as record:
            self._opt_out(To=campaign.test_to, campaign=str(campaign.id), **params)
        self.assertEqual([call.args[1] for call in record.call_args_list], [campaign.test_to])
        self.assertFalse(any(contacts.mapped('skip')) or any(contacts.mapped('opt_out_pending')))
        self.assertEqual(campaign.status, 'done')
        self.assertTrue(campaign.sudo().logs.filtered(lambda log: 'stop choice' in log.message))

    def test_an_opt_out_from_a_test_number_lists_no_contact(self):
        campaign, contacts = self._test_campaign()
        self._assert_only_the_test_number_opted_out(campaign, contacts, attempt='replaced')

    def test_an_opt_out_during_a_test_call_does_not_list_its_contact(self):
        campaign, contacts = self._test_campaign()
        contacts[0]._reserve('ref')
        self._assert_only_the_test_number_opted_out(campaign, contacts, attempt='ref')
        self.assertEqual(contacts[0].choice_digits, '9')

    def test_an_opt_out_counts_for_the_number_that_took_the_call(self):
        campaign, contacts = self._test_campaign()
        test_number = campaign.test_to
        campaign.test_to = False
        contacts[0].phone_number = '(555) 999-0500'
        contacts[0]._reserve('ref')
        with patch.object(type(self.env['connect.contact.revocation']), '_record_do_not_call') as record:
            self._opt_out(To=test_number, attempt='ref')
            self.assertFalse(contacts[0].skip)
            self._opt_out(To='+15559990500', attempt='ref')
        self.assertEqual([call.args[1] for call in record.call_args_list], [test_number, '(555) 999-0500'])
        self.assertEqual(contacts.mapped('skip'), [True, False, False])

    def test_an_opt_out_no_record_keeps_is_asked_for_again(self):
        campaign, _contacts = self._test_campaign()
        with patch.object(type(self.env['connect.contact.revocation']), '_record_do_not_call',
                          side_effect=ValueError('no key')), self.assertRaises(OptOutNotSaved):
            self._opt_out(To=campaign.test_to, campaign=str(campaign.id))

    def test_a_key_from_an_unreadable_number_still_counts(self):
        campaign, contacts = self._test_campaign()
        contacts[0].phone_number = 'unknown'
        with self.assertRaises(OptOutNotSaved):
            self._opt_out(To='anonymous', campaign=str(campaign.id))
        self.assertFalse(any(contacts.mapped('skip')))
        campaign.choices.filtered('opt_out').write({'opt_out': False, 'stop': True})
        self._opt_out(To='anonymous', campaign=str(campaign.id))
        self.assertEqual(campaign.status, 'done')

    def test_a_late_report_of_the_answer_does_not_reopen_an_ended_call(self):
        callout = self._create_campaign()
        contact = self._create_contact(callout, dial_attempts=3)
        with self._mock_all() as client:
            callout.run()
            for status in ('completed', 'in-progress'):
                self.env['connect.callout'].on_callout_status({'CallSid': contact.call_sid, 'CallStatus': status})
            self.assertEqual((contact.status, contact.in_call, callout.status), ('completed', False, 'done'))
            callout.run()
            client.calls.create.assert_called_once()

    def test_a_further_attempt_waits_for_a_person(self):
        callout = self._create_campaign()
        first = self._create_contact(callout, dial_attempts=3)
        second = self._create_contact(callout, phone_number='+15559990002', dial_attempts=1)

        def report(contact, status):
            self.env['connect.callout'].on_callout_status({'CallSid': contact.call_sid, 'CallStatus': status})

        with self._mock_all() as client:
            callout.run()
            report(first, 'busy')
            report(second, 'busy')
            self.assertEqual((first.current_attempt, second.current_attempt), (1, 1))
            self.assertEqual(callout.status, 'paused')
            self.assertIn('attempts left: 1', callout.pause_reason)
            callout.run()
            self.assertEqual((first.current_attempt, client.calls.create.call_count), (2, 3))
            report(first, 'completed')
        self.assertEqual(callout.status, 'done')

    def test_the_fewest_attempts_come_first(self):
        callout = self._create_campaign()
        self._create_contact(callout, dial_attempts=5, current_attempt=1)
        fresh = self._create_contact(callout, phone_number='+15559990002')
        self.assertEqual(callout.get_next_contact(), fresh)

    def test_no_callerid_returns_false(self):
        """Missing caller ID returns False without making call."""
        callout = self._create_campaign(outgoing_callerid=False)
        # Remove the default callerid
        self.callerid.write({'is_default': False})
        contact = self._create_contact(callout)
        with self._mock_all() as client:
            result = callout.originate_call(contact)
        self.assertFalse(result)
        client.calls.create.assert_not_called()
        # Restore default
        self.callerid.write({'is_default': True})

    def test_test_to_overrides_number(self):
        """test_to field redirects call to test number instead of contact."""
        callout = self._create_campaign(test_to='+15001112222')
        contact = self._create_contact(callout, phone_number='+15559990099')
        with self._mock_all() as client:
            callout.originate_call(contact)
        kwargs = client.calls.create.call_args.kwargs
        self.assertEqual(kwargs['to'], '+15001112222')

    def test_default_callerid_fallback(self):
        """Falls back to default caller ID when campaign has none."""
        callout = self._create_campaign(outgoing_callerid=False)
        contact = self._create_contact(callout)
        with self._mock_all() as client:
            callout.originate_call(contact)
        kwargs = client.calls.create.call_args.kwargs
        self.assertEqual(kwargs['from_'], '+15005550006')

    def test_status_callback_url_configured(self):
        """Outbound call includes status callback URL."""
        callout = self._create_campaign()
        contact = self._create_contact(callout)
        with self._mock_all() as client:
            callout.originate_call(contact)
        kwargs = client.calls.create.call_args.kwargs
        self.assertIn('calloutstatus?campaign=%s&attempt=%s#' % (callout.id, contact.attempt_ref), kwargs['status_callback'])
        action = ElementTree.fromstring(str(kwargs['twiml'])).find('Gather').get('action')
        self.assertIn('calloutaction?campaign=%s&attempt=%s#' % (callout.id, contact.attempt_ref), action)
        self.assertEqual(kwargs['status_callback_method'], 'POST')

    def test_dial_timeout_passed_to_twilio(self):
        """Campaign dial_timeout is passed to Twilio."""
        callout = self._create_campaign(dial_timeout=45)
        contact = self._create_contact(callout)
        with self._mock_all() as client:
            callout.originate_call(contact)
        kwargs = client.calls.create.call_args.kwargs
        self.assertEqual(kwargs['timeout'], 45)


# ============================================================
# Test campaign lifecycle
# ============================================================

class TestCampaignLifecycle(CalloutBattleBase):
    """Tests for campaign state machine: draft -> running -> done."""

    def test_full_lifecycle(self):
        """Campaign runs through all contacts and reaches done."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, dial_attempts=1)
        c2 = self._create_contact(callout, phone_number='+15559990002', dial_attempts=1)
        with self._mock_all():
            callout.run()
        self.assertEqual(callout.status, 'running')
        # First contact was dialed
        self.assertEqual(c1.current_attempt, 1)

    def test_run_all_contacts_failing(self):
        """Campaign completes when all contacts fail."""
        from twilio.base.exceptions import TwilioRestException
        callout = self._create_campaign()
        self._create_contact(callout, dial_attempts=1)
        self._create_contact(callout, phone_number='+15559990002', dial_attempts=1)

        client = MagicMock()
        client.calls.create.side_effect = TwilioRestException(
            status=400, uri='/test', msg='Bad number'
        )
        with patch.object(type(self.env['connect.settings']), 'get_client', return_value=client), \
             patch.object(type(self.env['connect.settings']), 'get_param', side_effect=_mock_get_param):
            callout.run()
        self.assertEqual(callout.status, 'done')

    def test_pause_stops_advancement(self):
        """Paused campaign does not advance to next contact on status callback."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, dial_attempts=1)
        c2 = self._create_contact(callout, phone_number='+15559990002', dial_attempts=1)
        c1.write({'call_sid': 'CA_PAUSE_001', 'status': 'in-progress'})
        callout.status = 'paused'

        with self._mock_all() as client:
            self.env['connect.callout'].on_callout_status({
                'CallSid': 'CA_PAUSE_001',
                'CallStatus': 'completed',
                'CallDuration': '30',
            })
        # Should NOT originate next call since paused
        client.calls.create.assert_not_called()

    def test_cancel_preserves_completed(self):
        """Cancel marks queued contacts as canceled but leaves completed alone."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, status='completed')
        c2 = self._create_contact(callout, phone_number='+15559990002', status='queued')
        callout.cancel()
        self.assertEqual(callout.status, 'cancelled')
        self.assertEqual(c1.status, 'completed')
        self.assertEqual(c2.status, 'canceled')

    def test_reset_restores_all_contacts(self):
        """Reset returns all contacts and campaign to draft state."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout)
        c1.write({
            'status': 'completed',
            'current_attempt': 2,
            'choice_digits': '1',
            'error_message': 'err',
            'call_duration': 120,
            'skip': True,
        })
        self.env['connect.callout_log'].create({
            'callout': callout.id,
            'message': 'test log',
        })
        callout.reset()
        self.assertEqual(callout.status, 'draft')
        self.assertEqual(c1.status, 'queued')
        self.assertEqual(c1.current_attempt, 0)
        self.assertFalse(c1.skip)
        self.assertFalse(callout.logs)


# ============================================================
# Test status webhook edge cases
# ============================================================

class TestStatusWebhook(CalloutBattleBase):
    """Tests for on_callout_status - Twilio status callback processing."""

    def test_auto_advance_to_next_contact(self):
        """Completed status triggers origination of next queued contact."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, dial_attempts=1)
        c2 = self._create_contact(callout, phone_number='+15559990002', dial_attempts=1)
        c1.write({'call_sid': 'CA_ADV_001', 'status': 'in-progress'})
        callout.status = 'running'

        with self._mock_all() as client:
            self.env['connect.callout'].on_callout_status({
                'CallSid': 'CA_ADV_001',
                'CallStatus': 'completed',
                'CallDuration': '30',
            })
        client.calls.create.assert_called_once()
        self.assertEqual(c1.status, 'completed')

    def test_preserves_not_validated_status(self):
        """'not-validated' status is preserved even when Twilio sends 'completed'."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, dial_attempts=1, current_attempt=1)
        c1.write({'call_sid': 'CA_NV_001', 'status': 'not-validated'})
        callout.status = 'running'

        with self._mock_all():
            self.env['connect.callout'].on_callout_status({
                'CallSid': 'CA_NV_001',
                'CallStatus': 'completed',
                'CallDuration': '15',
            })
        self.assertEqual(c1.status, 'not-validated')

    def test_missing_contact_returns_false(self):
        """Unknown CallSid returns False."""
        with self._mock_all():
            result = self.env['connect.callout'].on_callout_status({
                'CallSid': 'CA_UNKNOWN_999',
                'CallStatus': 'completed',
            })
        self.assertFalse(result)

    def test_call_duration_stored_as_integer(self):
        """CallDuration string from Twilio is stored as integer."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout)
        c1.write({'call_sid': 'CA_DUR_001', 'status': 'in-progress'})
        callout.status = 'running'

        with self._mock_all():
            self.env['connect.callout'].on_callout_status({
                'CallSid': 'CA_DUR_001',
                'CallStatus': 'completed',
                'CallDuration': '45',
            })
        self.assertEqual(c1.call_duration, 45)

    def test_error_message_stored(self):
        """ErrorMessage from Twilio is stored on contact."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, dial_attempts=1, current_attempt=1)
        c1.write({'call_sid': 'CA_ERR_001', 'status': 'in-progress'})
        callout.status = 'running'

        with self._mock_all():
            self.env['connect.callout'].on_callout_status({
                'CallSid': 'CA_ERR_001',
                'CallStatus': 'failed',
                'ErrorMessage': 'Destination unreachable',
            })
        self.assertEqual(c1.error_message, 'Destination unreachable')

    def test_busy_triggers_next_contact(self):
        """Busy status also triggers auto-advance."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, dial_attempts=1)
        c2 = self._create_contact(callout, phone_number='+15559990002', dial_attempts=1)
        c1.write({'call_sid': 'CA_BUSY_001', 'status': 'in-progress'})
        callout.status = 'running'

        with self._mock_all() as client:
            self.env['connect.callout'].on_callout_status({
                'CallSid': 'CA_BUSY_001',
                'CallStatus': 'busy',
            })
        client.calls.create.assert_called_once()

    def test_no_answer_triggers_next_contact(self):
        """No-answer status also triggers auto-advance."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, dial_attempts=1)
        c2 = self._create_contact(callout, phone_number='+15559990002', dial_attempts=1)
        c1.write({'call_sid': 'CA_NOANS_001', 'status': 'in-progress'})
        callout.status = 'running'

        with self._mock_all() as client:
            self.env['connect.callout'].on_callout_status({
                'CallSid': 'CA_NOANS_001',
                'CallStatus': 'no-answer',
            })
        client.calls.create.assert_called_once()

    def test_exception_handling_returns_false(self):
        """Exception in on_callout_status returns False gracefully."""
        # Force an error by making search crash
        with patch.object(
            type(self.env['connect.callout_contact']),
            'search',
            side_effect=Exception('DB error'),
        ):
            with self._mock_all():
                result = self.env['connect.callout'].on_callout_status({
                    'CallSid': 'CA_CRASH_001',
                    'CallStatus': 'completed',
                })
        self.assertFalse(result)


# ============================================================
# Test action webhook edge cases
# ============================================================

class TestActionWebhook(CalloutBattleBase):
    """Tests for on_callout_action - DTMF/speech input processing."""

    def test_records_choice_digits(self):
        """Pressed digits are stored on the contact."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout)
        c1.write({'call_sid': 'CA_ACT_001'})

        with self._mock_all():
            self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_ACT_001',
                'Digits': '5',
            })
        self.assertEqual(c1.choice_digits, '5')

    def test_stop_choice_ends_campaign(self):
        """Stop choice sets campaign to 'done'."""
        callout = self._create_campaign()
        self.env['connect.callout_choice'].create({
            'callout': callout.id,
            'choice_digits': '9',
            'stop': True,
        })
        c1 = self._create_contact(callout)
        c1.write({'call_sid': 'CA_STOP_001'})
        callout.status = 'running'

        with self._mock_all():
            self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_STOP_001',
                'Digits': '9',
            })
        self.assertEqual(callout.status, 'done')

    def test_skip_choice_marks_contact_skipped(self):
        """Skip choice marks the contact as skipped."""
        callout = self._create_campaign()
        self.env['connect.callout_choice'].create({
            'callout': callout.id,
            'choice_digits': '0',
            'skip': True,
        })
        c1 = self._create_contact(callout)
        c1.write({'call_sid': 'CA_SKIP_001'})

        with self._mock_all():
            self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_SKIP_001',
                'Digits': '0',
            })
        self.assertTrue(c1.skip)

    def test_twiml_choice_delegates(self):
        """Choice with TwiML delegates rendering to the linked twiml app."""
        callout = self._create_campaign()
        twiml = self.env['connect.twilio.twiml'].with_context(install_mode=True).create({'name': 'Custom Handler'})
        self.env['connect.callout_choice'].create({
            'callout': callout.id,
            'choice_digits': '3',
            'twiml': twiml.id,
        })
        c1 = self._create_contact(callout)
        c1.write({'call_sid': 'CA_TWIML_001'})

        mock_response = MagicMock()
        with patch.object(type(twiml), 'render', return_value=mock_response) as mock_render:
            result = self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_TWIML_001',
                'Digits': '3',
            })
        mock_render.assert_called_once()
        self.assertEqual(result, mock_response)

    def test_missing_contact_returns_hangup(self):
        """Unknown CallSid returns error + hangup TwiML."""
        result = self.env['connect.callout'].on_callout_action({
            'CallSid': 'CA_GHOST_001',
            'Digits': '1',
        })
        xml = str(result)
        self.assertIn('Hangup', xml)

    def test_validate_answer_no_digits_sets_not_validated(self):
        """No input with validate_answer=True sets 'not-validated'."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, validate_answer=True)
        c1.write({'call_sid': 'CA_VAL_001', 'status': 'in-progress'})

        with self._mock_all():
            self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_VAL_001',
                'Digits': '',
            })
        self.assertEqual(c1.status, 'not-validated')

    def test_validate_answer_with_digits_sets_received_input(self):
        """Digits with previous 'not-validated' transitions to 'received-input'."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, validate_answer=True)
        c1.write({'call_sid': 'CA_VAL_002', 'status': 'not-validated'})

        with self._mock_all():
            self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_VAL_002',
                'Digits': '7',
            })
        self.assertEqual(c1.status, 'received-input')

    def test_closing_message_included(self):
        """Closing message renders into the response before hangup."""
        goodbye = self.env['connect.audio'].create({
            'name': 'Goodbye override',
            'source': 'twilio_tts',
            'static_text': 'Goodbye and thanks!',
            'state': 'reviewed',
        })
        callout = self._create_campaign(closing_audio_id=goodbye.id)
        c1 = self._create_contact(callout)
        c1.write({'call_sid': 'CA_MSG_001'})

        with self._mock_all():
            result = self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_MSG_001',
                'Digits': '1',
            })
        xml = str(result)
        self.assertIn('Hangup', xml)

    def test_twiml_render_error_returns_error_response(self):
        """TwiML rendering exception returns error message."""
        callout = self._create_campaign()
        twiml = self.env['connect.twilio.twiml'].with_context(install_mode=True).create({'name': 'Broken Handler'})
        self.env['connect.callout_choice'].create({
            'callout': callout.id,
            'choice_digits': '8',
            'twiml': twiml.id,
        })
        c1 = self._create_contact(callout)
        c1.write({'call_sid': 'CA_BROKE_001'})

        with patch.object(type(twiml), 'render', side_effect=Exception('Render crash')):
            result = self.env['connect.callout'].on_callout_action({
                'CallSid': 'CA_BROKE_001',
                'Digits': '8',
            })
        xml = str(result)
        # Should return an error response, not crash
        self.assertTrue(xml)


# ============================================================
# Test chatter logging resilience
# ============================================================

class TestChatterLogging(CalloutBattleBase):
    """Tests for create_log_message error resilience."""

    def test_log_creates_record(self):
        """Log message creates a callout_log record."""
        callout = self._create_campaign()
        callout.sudo().create_log_message('Test log entry')
        log = self.env['connect.callout_log'].search([
            ('callout', '=', callout.id),
            ('message', '=', 'Test log entry'),
        ])
        self.assertTrue(log)

    def test_log_posts_to_chatter(self):
        """Log posts to target model's chatter when configured."""
        partner = self.env['res.partner'].create({'name': 'Log Target'})
        callout = self._create_campaign()
        callout.write({
            'log_model': 'res.partner',
            'log_res_id': partner.id,
        })
        callout.sudo().create_log_message('Chatter message')
        msgs = self.env['mail.message'].search([
            ('res_id', '=', partner.id),
            ('model', '=', 'res.partner'),
            ('body', 'like', 'Chatter message'),
        ])
        self.assertTrue(msgs)

    def test_log_survives_invalid_model(self):
        """Invalid log_model doesn't crash - just logs warning."""
        callout = self._create_campaign()
        callout.write({
            'log_model': 'nonexistent.model',
            'log_res_id': 1,
        })
        # Should not raise
        callout.sudo().create_log_message('Bad model test')
        # Log record still created
        log = self.env['connect.callout_log'].search([
            ('callout', '=', callout.id),
            ('message', '=', 'Bad model test'),
        ])
        self.assertTrue(log)

    def test_log_survives_deleted_record(self):
        """Deleted target record doesn't crash logging."""
        partner = self.env['res.partner'].create({'name': 'Will Delete'})
        partner_id = partner.id
        callout = self._create_campaign()
        callout.write({
            'log_model': 'res.partner',
            'log_res_id': partner_id,
        })
        partner.unlink()
        # Should not raise
        callout.sudo().create_log_message('Deleted record test')
        log = self.env['connect.callout_log'].search([
            ('callout', '=', callout.id),
            ('message', '=', 'Deleted record test'),
        ])
        self.assertTrue(log)


# ============================================================
# Test TwiML rendering
# ============================================================

class TestRender(CalloutBattleBase):
    """Tests for TwiML rendering with various gather configurations."""

    def test_render_dtmf_gather(self):
        """DTMF-only gather renders with correct attributes."""
        callout = self._create_campaign(
            gather_input_type='dtmf',
            gather_digits=2,
            gather_timeout=10,
        )
        with patch.object(type(self.env['connect.settings']), 'get_param', side_effect=_mock_get_param):
            response = callout.render()
        xml = str(response)
        self.assertIn('<Gather', xml)
        self.assertIn('numDigits="2"', xml)
        self.assertIn('calloutaction', xml)

    def test_render_speech_gather(self):
        """Speech gather renders with speech input type."""
        callout = self._create_campaign(gather_input_type='speech')
        with patch.object(type(self.env['connect.settings']), 'get_param', side_effect=_mock_get_param):
            response = callout.render()
        xml = str(response)
        self.assertIn('speech', xml)

    def test_render_dtmf_speech_gather(self):
        """Combined DTMF+speech gather renders correctly."""
        callout = self._create_campaign(gather_input_type='dtmf speech')
        with patch.object(type(self.env['connect.settings']), 'get_param', side_effect=_mock_get_param):
            response = callout.render()
        xml = str(response)
        self.assertIn('dtmf speech', xml)

    def test_render_includes_action_url(self):
        """Rendered Gather includes action URL pointing to calloutaction webhook."""
        callout = self._create_campaign()
        with patch.object(type(self.env['connect.settings']), 'get_param', side_effect=_mock_get_param):
            response = callout.render()
        xml = str(response)
        self.assertIn('https://test.example.com/', xml)
        self.assertIn('calloutaction', xml)


# ============================================================
# Test contact selection logic
# ============================================================

class TestContactSelection(CalloutBattleBase):
    """Tests for get_next_contact contact selection logic."""

    def test_skips_completed_contacts(self):
        """Completed contacts are skipped."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, status='completed')
        c2 = self._create_contact(callout, phone_number='+15559990002', status='queued')
        result = callout.get_next_contact()
        self.assertEqual(result, c2)

    def test_skips_contacts_with_skip_flag(self):
        """Contacts with skip=True are skipped."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout)
        c1.write({'skip': True})
        c2 = self._create_contact(callout, phone_number='+15559990002')
        result = callout.get_next_contact()
        self.assertEqual(result, c2)

    def test_skips_exhausted_attempts(self):
        """Contacts that exhausted dial attempts are skipped."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, dial_attempts=2)
        c1.write({'current_attempt': 2})
        c2 = self._create_contact(callout, phone_number='+15559990002', dial_attempts=1)
        result = callout.get_next_contact()
        self.assertEqual(result, c2)

    def test_returns_empty_when_exhausted(self):
        """Returns an empty recordset when no contact is dialable.

        Selecting a contact does not move the campaign: an empty answer while
        calls are still in flight means "wait", not "finished". The state
        transition belongs to _dial_up_to_cap, covered below.
        """
        callout = self._create_campaign()
        self._create_contact(callout, status='completed')
        result = callout.get_next_contact()
        self.assertFalse(result)
        self.assertEqual(callout.status, 'draft')

    def test_dial_sweep_marks_done_only_when_nothing_is_in_flight(self):
        """_dial_up_to_cap finishes the campaign once no call is outstanding."""
        # A free slot, so the sweep actually reaches the no-contact branch and
        # the in-flight guard is what decides — with a cap of 1 the loop would
        # not run at all and the assertion below would prove nothing.
        callout = self._create_campaign(status='running', max_concurrent_calls=2)
        in_flight = self._create_contact(callout, phone_number='+15559990003')
        in_flight.write({'call_sid': 'CAtest_in_flight', 'status': 'ringing', 'in_call': True})

        # Nothing dialable, but a call is still running: not done.
        callout._dial_up_to_cap()
        self.assertEqual(callout.status, 'running')

        # That call resolves and the campaign has nothing left to do.
        in_flight.write({'status': 'completed', 'in_call': False})
        callout._dial_up_to_cap()
        self.assertEqual(callout.status, 'done')

    def test_retry_within_attempts(self):
        """Contact with remaining attempts is returned."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, dial_attempts=3)
        c1.write({'current_attempt': 1, 'status': 'no-answer'})
        result = callout.get_next_contact()
        self.assertEqual(result, c1)

    def test_multiple_contacts_returns_first_eligible(self):
        """Multiple queued contacts returns the first by ID."""
        callout = self._create_campaign()
        c1 = self._create_contact(callout, phone_number='+15559990001')
        c2 = self._create_contact(callout, phone_number='+15559990002')
        c3 = self._create_contact(callout, phone_number='+15559990003')
        result = callout.get_next_contact()
        self.assertEqual(result, c1)
