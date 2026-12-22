# -*- coding: utf-8 -*-
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo.exceptions import UserError, ValidationError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from ..tools.contact_contract import Hit
from .common_contact import ContactCommon

NUMBER = '+12025550142'
# 18:00 UTC on a Wednesday: 10:00 in Los Angeles, 13:00 in New York.
LA_TEN = datetime(2026, 12, 23, 18, 0)
# 16:30 UTC on a Wednesday: 08:30 in Los Angeles, 11:30 in New York.
LA_EIGHT_THIRTY = datetime(2026, 12, 23, 16, 30)


@tagged('post_install', '-at_install')
class TestAiCallGate(ContactCommon):
    """AI voice calls: consent, calling window and disclosure, decided by a
    Connect user without administrator rights."""

    def setUp(self):
        super().setUp()
        self.company = self.env.company
        self.company.write({
            'connect_ai_call_start': 9.0, 'connect_ai_call_end': 20.0,
            'connect_ai_call_sun': False, 'connect_ai_call_wed': True,
        })
        self.user = new_test_user(
            self.env, login='ai_call_user', groups='base.group_user,connect.group_user')
        self.uenv = self.env(user=self.user)
        self.partner = self.env['res.partner'].create({
            'name': 'Callee', 'phone': NUMBER, 'tz': 'America/Los_Angeles'})
        self.Gate = self.uenv['connect.contact.gate']
        self.Consent = self.uenv['connect.contact.consent']

    def grant(self, kind='informational', partner=None, number=NUMBER, when=None):
        return self.Consent.create({
            'partner_id': (partner or self.partner).id,
            'phone_e164': number,
            'kind': kind,
            'source': 'web_form',
            'wording': 'I agree to receive automated calls from this company.',
            'granted_at': when or datetime(2026, 12, 1),
        })

    def admit(self, at=LA_TEN, partner=None, category='transactional', **kwargs):
        partner = self.partner if partner is None else partner
        with patch.object(type(self.Gate), '_now', return_value=at):
            return self.Gate._admit_ai_call(
                NUMBER, partner=partner or None, res_model='res.partner',
                res_id=partner.id if partner else 0, category=category, **kwargs)

    def refused(self, *args, **kwargs):
        return self.refusal(self.admit, *args, **kwargs)

    def assert_refused(self, decision, code):
        self.assertEqual(decision['code'], code)
        row = self.env['connect.contact.decision'].sudo().browse(decision['decision_id'])
        self.assertEqual((row.channel, row.verdict, row.code, row.enforced), ('ai_voice', 'deny', code, True))
        notes = self.partner.message_ids.filtered(lambda m: code in (m.body or ''))
        self.assertTrue(notes, 'no chatter note for %s' % code)

    # 1
    def test_no_consent_is_refused(self):
        self.assert_refused(self.refused(), 'consent_missing')

    def test_missing_partner_is_refused(self):
        decision = self.refusal(self.admit, partner=False)
        self.assertEqual(decision['code'], 'consent_missing')

    def test_refusal_without_raising_is_returned_and_noted(self):
        decision = self.admit(raising=False)
        self.assert_refused(decision, 'consent_missing')

    # 2
    def test_revoked_consent_is_refused(self):
        self.grant()._revoke('asked staff')
        self.assert_refused(self.refused(), 'consent_revoked')

    def test_text_opt_out_after_grant_is_refused(self):
        self.grant()
        self.revoke(NUMBER, '+12025550100', 'STOP')
        self.assert_refused(self.refused(), 'consent_revoked')

    def test_do_not_call_after_grant_is_refused(self):
        self.grant()
        self.env['connect.contact.revocation']._record_do_not_call(self.company, NUMBER, 'test_optout')
        self.assert_refused(self.refused(), 'consent_revoked')

    def test_consent_dated_in_the_future_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.grant(when=datetime.now() + timedelta(days=30))

    def test_revoked_consent_cannot_be_changed_or_deleted(self):
        consent = self.grant()
        with self.assertRaises(UserError):
            consent.unlink()
        with self.assertRaises(UserError):
            consent.write({'kind': 'marketing'})
        consent._revoke('asked staff')
        self.assertEqual(consent.state, 'revoked')
        with self.assertRaises(UserError):
            consent.write({'revoked_at': False})

    # 3
    def test_informational_consent_refuses_marketing(self):
        self.grant('informational')
        self.assert_refused(self.refused(category='marketing'), 'consent_kind')

    def test_marketing_consent_admits_either(self):
        consent = self.grant('marketing')
        self.assertEqual(self.admit(category='marketing')['consent_id'], consent.id)
        self.assertEqual(self.admit(category='transactional')['consent_id'], consent.id)

    # 4
    def test_window_follows_the_partner_zone(self):
        self.env.user.tz = 'America/New_York'
        self.grant()
        self.assert_refused(self.refused(at=LA_EIGHT_THIRTY), 'schedule_window')
        decision = self.admit(at=LA_TEN)
        self.assertEqual(decision['verdict'], 'allow')

    # 5
    def test_number_spanning_zones_must_hold_in_all(self):
        self.partner.tz = False
        self.grant()
        zones = ['America/New_York', 'America/Los_Angeles']
        with patch.object(type(self.Gate), '_number_time_zones', return_value=zones):
            self.assert_refused(self.refused(at=LA_EIGHT_THIRTY), 'schedule_window')
            self.assertEqual(self.admit(at=LA_TEN)['verdict'], 'allow')

    # 6
    def test_unknown_zone_is_refused(self):
        self.partner.tz = False
        self.company.partner_id.tz = 'America/New_York'
        self.grant()
        with patch.object(type(self.Gate), '_number_time_zones', return_value=[]):
            self.assert_refused(self.refused(), 'schedule_tz_unknown')

    def test_sunday_is_outside_the_default_days(self):
        self.grant()
        sunday = LA_TEN + timedelta(days=4)
        self.assert_refused(self.refused(at=sunday), 'schedule_window')

    # 7
    def test_window_and_disclosure_bounds(self):
        for vals in ({'connect_ai_call_start': 7.5}, {'connect_ai_call_end': 21.5},
                     {'connect_ai_call_start': 12.0, 'connect_ai_call_end': 11.0},
                     {'connect_ai_disclosure_text': '   '},
                     {'connect_ai_disclosure_text': 'This is an automated call.'}):
            with self.subTest(vals=vals), self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.company.write(vals)
                self.company.flush_recordset()

    def test_default_disclosure_names_the_company(self):
        text = self.company._connect_ai_disclosure()
        self.assertIn(self.company.name, text)
        self.assertTrue(text.startswith('This is an automated call from'))

    # 8 (the connect half: what an allowed call carries)
    def test_allowed_call_carries_disclosure_and_consent(self):
        consent = self.grant()
        decision = self.admit()
        self.assertEqual(decision['verdict'], 'allow')
        self.assertEqual(decision['consent_id'], consent.id)
        self.assertEqual(decision['disclosure'], self.company._connect_ai_disclosure())
        self.assertEqual(decision['category'], 'transactional')
        call = self.env['connect.call'].sudo().create({'called': NUMBER})
        call._record_ai_disclosure(decision['disclosure'], consent, decision['category'])
        self.assertEqual(call.ai_consent_id, consent)
        self.assertEqual(call.ai_call_category, 'transactional')
        self.assertTrue(call.ai_disclosed_at)
        self.assertEqual(call.ai_disclosure_text, decision['disclosure'])

    # 10 (the gate's half)
    def test_provider_dialed_call_is_refused(self):
        self.grant()
        self.assert_refused(self.refused(dial='provider'), 'agent_provider_dial')

    def test_observe_state_does_not_relax_ai_calls(self):
        self.set_state('consent', 'observe')
        self.assert_refused(self.refused(), 'consent_missing')

    # 11: a fault of the gate refuses an AI call in every stage
    @mute_logger('odoo.addons.connect.models.contact_gate')
    def test_gate_fault_in_any_stage_refuses(self):
        self.grant()
        for stage in ('revocation_reach', 'coverage', 'category', 'consent', 'schedule', 'content'):
            with self.subTest(stage=stage), patch.object(
                    type(self.Gate), '_stage_%s' % stage, side_effect=RuntimeError('boom')):
                decision = self.admit(raising=False)
                self.assertEqual((decision['verdict'], decision['code'], decision['enforced']),
                                 ('deny', 'gate_error', True))

    @mute_logger('odoo.addons.connect.models.contact_gate')
    def test_state_read_fault_refuses(self):
        self.grant()
        with patch.object(type(self.Gate), '_state', side_effect=RuntimeError('unreadable')):
            decision = self.admit(raising=False)
        self.assertEqual((decision['verdict'], decision['code'], decision['enforced']),
                         ('deny', 'gate_error', True))

    def test_unregistered_code_refuses(self):
        self.grant()
        with self.no_unregistered_raise(), patch.object(
                type(self.Gate), '_stage_category', return_value=[Hit('no_such_code')]):
            decision = self.admit(raising=False)
        self.assertEqual((decision['verdict'], decision['code']), ('deny', 'gate_error'))

    @mute_logger('odoo.addons.connect.models.contact_gate')
    def test_unrecorded_decision_refuses(self):
        self.grant()
        Decision = type(self.env['connect.contact.decision'])
        with patch.object(Decision, '_append', side_effect=RuntimeError('ledger down')):
            decision = self.admit(raising=False)
        self.assertEqual((decision['verdict'], decision['code']), ('deny', 'gate_error'))

    # 12
    def test_human_call_takes_no_ai_decision(self):
        request = self.request(origin='iap', channel='call', to=NUMBER, path='dial_guard')
        decision = self.gate._decide(request)
        self.assertEqual(decision['verdict'], 'allow')
        self.assertFalse(self.decisions(channel='ai_voice'))

    def test_partner_smart_button_counts_consent(self):
        self.grant()
        self.partner.invalidate_recordset()
        self.assertEqual(self.partner.connect_ai_consent_count, 1)
        action = self.partner.action_connect_ai_consent()
        self.assertEqual(action['res_model'], 'connect.contact.consent')
