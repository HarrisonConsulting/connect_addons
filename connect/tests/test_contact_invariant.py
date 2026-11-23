# -*- coding: utf-8 -*-
"""Deploy day: nothing production sends today is refused, except under the
safety switches and revocations the path's provider already honours."""
from unittest.mock import patch

from odoo.addons.connect.models.settings import Settings as CoreSettings
from odoo.addons.sms.tools.sms_api import SmsApi
from odoo.exceptions import UserError
from odoo.tests import tagged

from ..tools.contact_contract import ContactRefused
from .common_contact import ContactCommon

NUMBER = '+12025550101'


class FakeIapApi(SmsApi):
    """IAP's own client with the carrier request replaced."""
    sent = []

    def _contact_iap(self, local_endpoint, params, timeout=15):
        FakeIapApi.sent.extend(n['uuid'] for m in params['messages'] for n in m['numbers'])
        return [{'uuid': n['uuid'], 'state': 'success'} for m in params['messages'] for n in m['numbers']]


@tagged('post_install', '-at_install')
class TestContactInvariant(ContactCommon):

    def setUp(self):
        super().setUp()
        FakeIapApi.sent = []
        self.partner = self.env['res.partner'].create({'name': 'Invariant', 'phone': NUMBER})

    def _sms(self, number=NUMBER):
        return self.env['sms.sms'].sudo().create({'number': number, 'body': 'Hello', 'partner_id': self.partner.id})

    def test_comment_mode_sms_on_iap_and_sms_twilio_unchanged(self):
        self.blacklist(NUMBER)
        sms = self._sms()
        sms._send_with_api(FakeIapApi(self.env), unlink_sent=False)
        self.assertEqual(FakeIapApi.sent, [sms.uuid])
        self.assertEqual(sms.state, 'pending')
        row = self.decisions(origin_key='iap')[-1]
        self.assertEqual((row.verdict, row.would_verdict, row.code), ('allow', 'deny', 'revocation_reach'))
        self.assertFalse(row.enforced)

        twilio_api = type('SmsApiTwilio', (FakeIapApi,), {})
        other = self._sms()
        other._send_with_api(twilio_api(self.env), unlink_sent=False)
        self.assertIn(other.uuid, FakeIapApi.sent)
        self.assertEqual(self.decisions(origin_key='sms_twilio')[-1].verdict, 'allow')

    def test_blacklist_lift_is_seen_live(self):
        entry = self.blacklist(NUMBER)
        listed = self.gate._decide(self.request(to=NUMBER))
        self.assertIn(('revocation_reach', 'revocation_reach'), self.hits(listed))
        entry.action_archive()
        lifted = self.gate._decide(self.request(to=NUMBER))
        self.assertNotIn(('revocation_reach', 'revocation_reach'), self.hits(lifted))

    def test_originate_on_an_ungated_provider_is_observed(self):
        self.blacklist(NUMBER)
        settings = self.env['connect.settings'].sudo()
        with patch.object(type(settings), '_get_originate_provider', return_value='elsewhere'), \
                patch.object(CoreSettings, 'originate_call', return_value='called'):
            self.assertEqual(settings.originate_call(NUMBER, res_model='res.partner', res_id=self.partner.id), 'called')
        row = self.decisions(origin_key='elsewhere')[-1]
        self.assertEqual((row.channel, row.verdict, row.enforced), ('call', 'allow', False))
        self.assertIn(('no_gate_for_provider', 'coverage'), self.hits({'decision_id': row.id}))

    def test_kill_switch_refuses_every_path(self):
        settings = self.env['connect.settings'].sudo()
        with self.kill_switch():
            sms = self._sms()
            sms._send_with_api(FakeIapApi(self.env), unlink_sent=False)
            self.assertEqual((sms.state, sms.failure_type), ('error', 'sms_contact_refused'))
            self.assertFalse(FakeIapApi.sent)
            with patch.object(type(settings), '_get_originate_provider', return_value='elsewhere'), \
                    patch.object(CoreSettings, 'originate_call', return_value='called'):
                with self.assertRaises(ContactRefused):
                    settings.originate_call(NUMBER)
            with patch.object(type(settings), '_get_message_provider', return_value='elsewhere'):
                with self.assertRaises(ContactRefused):
                    self.env['connect.message'].send(NUMBER, 'Hello')
            api = self.env.company._get_sms_api_class()(self.env)
            with patch.object(SmsApi, '_contact_iap', side_effect=AssertionError('carrier reached')):
                results = api._send_sms_batch([{'content': 'Hi', 'numbers': [{'number': NUMBER, 'uuid': 'u1'}]}])
            state = 'sms_optout' if self.gate._trace_lacks_refused() else 'sms_contact_refused'
            self.assertEqual(results, [{'uuid': 'u1', 'state': state}])
        refusals = self.decisions(code='kill_switch')
        self.assertEqual(set(refusals.mapped('enforced')), {True})
        self.assertEqual(set(refusals.mapped('path')), {'wrapper', 'fallback'})

    def test_message_send_without_kill_switch_reaches_the_provider(self):
        settings = self.env['connect.settings'].sudo()
        # A plain try: assertRaises rolls back a savepoint, and with it the
        # decision the gate wrote on this cursor.
        with patch.object(type(settings), '_get_message_provider', return_value='elsewhere'):
            try:
                self.env['connect.message'].send(NUMBER, 'Hello')
            except ContactRefused:
                self.fail('the send was refused')
            except UserError:
                pass
            else:
                self.fail('the send to an unknown provider raised nothing')
        self.assertEqual(self.decisions(origin_key='elsewhere')[-1].verdict, 'allow')
