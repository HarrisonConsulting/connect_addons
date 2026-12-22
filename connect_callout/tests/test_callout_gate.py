# -*- coding: utf-8 -*-
from datetime import datetime
from unittest.mock import patch

from odoo.tests import new_test_user, tagged

from .test_callout_battle import CalloutBattleBase, _mock_get_param

CALLEE = '+12025550188'
# A Wednesday, 10:00 in New York.
WEDNESDAY_TEN = datetime(2026, 12, 23, 15, 0)


@tagged('post_install', '-at_install')
class TestCalloutGate(CalloutBattleBase):
    """A callout is an artificial-voice call: the contact gate decides each
    contact before it is dialed, and the callee hears the disclosure first."""

    def setUp(self):
        super().setUp()
        self.env['connect.contact.gate']._ensure_install_state(self.env.company)
        self.registry_enter_test_mode()
        self.manager = new_test_user(
            self.env, login='callout_gate_manager', groups='base.group_user,connect.group_admin')
        self.partner = self.env['res.partner'].create({
            'name': 'Callout callee', 'phone': CALLEE, 'tz': 'America/New_York'})
        callout = self._create_campaign(contact_category='transactional')
        self.contact = self._create_contact(
            callout, phone_number=CALLEE, partner=self.partner.id, dial_attempts=3)
        # The manager runs a campaign of their own; the callout record rules
        # admit its creator.
        for record in (callout, self.contact):
            self.env.cr.execute(
                'UPDATE %s SET create_uid = %%s WHERE id = %%s' % record._table, [self.manager.id, record.id])
            record.invalidate_recordset(['create_uid'])
        self.callout = callout.with_user(self.manager)
        self.startPatcher(patch.object(type(self.env['connect.contact.gate']), '_now',
                                       return_value=WEDNESDAY_TEN))

    def dial(self):
        client = self._mock_client()
        with patch.object(type(self.env['connect.settings']), 'get_client', return_value=client), \
                patch.object(type(self.env['connect.settings']), 'get_param', side_effect=_mock_get_param), \
                patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
            self.callout.run()
        return client

    def consent(self, kind='informational'):
        return self.env['connect.contact.consent'].create({
            'partner_id': self.partner.id, 'phone_e164': CALLEE, 'kind': kind,
            'source': 'keypress', 'wording': 'Press 1 to allow automated calls from us.'})

    def test_contact_without_consent_is_blocked_and_not_retried(self):
        client = self.dial()
        client.calls.create.assert_not_called()
        self.assertEqual((self.contact.status, self.contact.error_message), ('blocked', 'consent_missing'))
        self.assertTrue(self.contact.done_status)
        self.assertFalse(self.callout.get_next_contact())
        row = self.env['connect.contact.decision'].sudo().search(
            [('channel', '=', 'ai_voice'), ('res_model', '=', 'connect.callout')], order='id desc', limit=1)
        self.assertEqual((row.verdict, row.code), ('deny', 'consent_missing'))
        self.assertTrue(self.partner.message_ids.filtered(lambda m: 'consent_missing' in (m.body or '')))

    def test_marketing_campaign_needs_marketing_consent(self):
        self.consent('informational')
        self.callout.sudo().contact_category = 'marketing'
        client = self.dial()
        client.calls.create.assert_not_called()
        self.assertEqual(self.contact.error_message, 'consent_kind')

    def test_consented_contact_is_dialed_and_hears_the_disclosure_first(self):
        self.consent()
        client = self.dial()
        client.calls.create.assert_called_once()
        twiml = str(client.calls.create.call_args.kwargs['twiml'])
        disclosure = self.env.company._connect_ai_disclosure()
        body = twiml.split('<Response>', 1)[1]
        self.assertTrue(body.startswith('<Say') or body.startswith('<Play'), body[:80])
        if body.startswith('<Say'):
            self.assertIn(disclosure, body.split('</Say>', 1)[0])
        self.assertLess(body.index(disclosure if body.startswith('<Say') else '<Play'), body.index('<Gather'))

    def test_opt_out_choice_writes_do_not_call_and_blocks_the_next_call(self):
        self.consent()
        self.callout.sudo().write({'choices': [(0, 0, {'choice_digits': '9', 'opt_out': True})]})
        self.dial()
        self.contact.sudo().write({'status': 'in-progress'})
        with patch.object(type(self.env['connect.settings']), 'get_param', side_effect=_mock_get_param):
            self.env['connect.callout'].sudo().on_callout_action(
                {'CallSid': self.contact.call_sid, 'Digits': '9'})
        row = self.env['connect.contact.revocation'].sudo().search(
            [('kind', '=', 'do_not_call'), ('source', '=', 'connect_callout')])
        self.assertEqual(len(row), 1)
        self.assertTrue(self.contact.skip)
        decision = self.env['connect.contact.gate']._admit_ai_call(
            CALLEE, partner=self.partner, category='transactional', raising=False)
        self.assertEqual(decision['code'], 'consent_revoked')

    def status(self, client, call_status):
        with patch.object(type(self.env['connect.settings']), 'get_client', return_value=client), \
                patch.object(type(self.env['connect.settings']), 'connect_reload_view'):
            return self.env['connect.callout'].sudo().on_callout_status(
                {'CallSid': self.contact.call_sid, 'CallStatus': call_status})

    def test_consent_withdrawn_while_ringing_hangs_up_at_answer(self):
        consent = self.consent()
        client = self.dial()
        client.calls.create.assert_called_once()
        consent._revoke('asked staff while it rang')
        self.status(client, 'in-progress')
        client.calls.assert_called_with(self.contact.call_sid)
        client.calls.return_value.update.assert_called_once_with(status='completed')
        self.assertEqual((self.contact.status, self.contact.error_message), ('blocked', 'consent_revoked'))
        self.status(client, 'completed')
        self.assertEqual(self.contact.status, 'blocked')

    def test_consented_contact_is_kept_at_answer(self):
        self.consent()
        client = self.dial()
        self.status(client, 'in-progress')
        client.calls.return_value.update.assert_not_called()
        self.assertEqual(self.contact.status, 'in-progress')

    def test_opt_out_that_cannot_be_recorded_is_kept_noted_and_retried(self):
        self.consent()
        self.callout.sudo().write({'choices': [(0, 0, {'choice_digits': '9', 'opt_out': True})]})
        self.dial()
        Revocation = type(self.env['connect.contact.revocation'])
        with patch.object(Revocation, '_record_do_not_call', side_effect=ValueError('no key')), \
                patch.object(type(self.env['connect.settings']), 'get_param', side_effect=_mock_get_param):
            self.env['connect.callout'].sudo().on_callout_action(
                {'CallSid': self.contact.call_sid, 'Digits': '9'})
        self.assertTrue(self.contact.skip)
        self.assertTrue(self.contact.opt_out_pending)
        self.assertTrue(self.partner.message_ids.filtered(lambda m: 'could not be recorded' in (m.body or '')))
        self.callout.sudo()._dial_up_to_cap()
        self.assertFalse(self.contact.opt_out_pending)
        row = self.env['connect.contact.revocation'].sudo().search(
            [('kind', '=', 'do_not_call'), ('source', '=', 'connect_callout')])
        self.assertEqual(row.company_id, self.callout.company_id)
