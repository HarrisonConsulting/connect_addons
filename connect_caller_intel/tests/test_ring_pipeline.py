from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

TRUSTED_NUMBER = '+14155552671'
SPOOF_NUMBER = '+14155552672'
SPAM_NUMBER = '+14155552673'
WARM_NUMBER = '+14155552674'
OWN_DID = '+13125551234'


@tagged('post_install', '-at_install')
class TestRingPipeline(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Channel = cls.env['connect.channel']
        cls.Call = cls.env['connect.call']
        cls.partner = cls.env['res.partner'].create({'name': 'Acme Plumbing', 'phone': TRUSTED_NUMBER})
        cls.sid_seq = 0

    def _sid(self):
        type(self).sid_seq += 1
        return 'CAring%04d' % self.sid_seq

    def _params(self, caller, **extra):
        params = {
            'CallSid': self._sid(), 'Caller': caller, 'Called': OWN_DID, 'To': OWN_DID,
            'Direction': 'inbound', 'CallStatus': 'initiated',
        }
        params.update(extra)
        return params

    def _ring(self, caller, partner=None, **extra):
        """Post a Twilio inbound webhook through the real adapter chain."""
        Partner = type(self.env['res.partner'])
        found = partner or self.env['res.partner']
        with patch.object(Partner, 'get_partner_by_number', return_value=found):
            call_id = self.Call.on_call_status(self._params(caller, **extra))
        return self.Call.browse(call_id)

    def _channel(self, caller, **vals):
        return self.Channel.create(dict({
            'sid': self._sid(), 'caller': caller, 'called': OWN_DID,
            'technical_direction': 'inbound', 'status': 'ringing'}, **vals))

    def test_attested_contact_is_stored_and_trusted(self):
        """StirVerstat passed-A from a known contact stores attestation, a signal and a trusted verdict."""
        call = self._ring(TRUSTED_NUMBER, partner=self.partner, StirVerstat='TN-Validation-Passed-A',
                          CallerName='ACME PLUMBING')
        channel = call.channels
        self.assertEqual(channel.caller_attestation, 'A')
        self.assertEqual(channel.caller_cnam, 'ACME PLUMBING')
        self.assertEqual(channel.caller_npanxx, '415555')
        self.assertEqual(channel.caller_reputation_id.e164, TRUSTED_NUMBER)
        self.assertEqual(channel.caller_reputation_id.attest_a_count, 1)
        self.assertEqual(call.caller_verdict, 'trusted')
        self.assertEqual(call.caller_signal_ids.mapped('code'), ['trusted_known'])
        self.assertEqual(call.caller_commercial_partner_id, self.partner.commercial_partner_id)

    def test_failed_validation_stays_a_signature_check(self):
        """A failed StirVerstat keeps the signature check and does not raise a spoof alert."""
        user = self.env.ref('base.user_admin')
        channel = self._channel(SPOOF_NUMBER, called_user=user.id)
        Bus = type(self.env['bus.bus'])
        with patch.object(Bus, '_sendone') as sendone:
            channel._caller_intel_ingest({'attestation': 'failed'})
        spoof_alerts = [
            call for call in sendone.call_args_list
            if len(call.args) > 1 and call.args[1] == 'connect_spoof_alert']
        self.assertFalse(spoof_alerts)
        signals = self.env['connect.caller.signal'].search([('channel_id', '=', channel.id)])
        failed = signals.filtered(lambda signal: signal.code == 'attest_failed')
        self.assertEqual(failed.severity, 'warn')
        self.assertEqual(failed.reason, 'Carrier signature validation failed')
        call = self._ring(SPOOF_NUMBER, StirVerstat='TN-Validation-Failed-A')
        self.assertEqual(call.channels.caller_attestation, 'failed')
        self.assertEqual(call.caller_verdict, 'unknown')
        self.assertEqual(call.caller_risk_score, 0.0)
        self.assertIn('Carrier signature validation failed', call.caller_intel_summary)

    def test_ingest_failure_does_not_break_the_event(self):
        """An exception inside the heuristics leaves the event processed and the call unflagged."""
        with patch('odoo.addons.connect_caller_intel.models.channel.heuristics.evaluate',
                   side_effect=RuntimeError('boom')), self.assertLogs(
                'odoo.addons.connect_caller_intel.models.channel', level='WARNING') as logs:
            call = self._ring(SPOOF_NUMBER, StirVerstat='TN-Validation-Passed-A')
        self.assertTrue(call)
        self.assertTrue(call.channels)
        self.assertFalse(call.channels.caller_attestation)
        self.assertEqual(call.caller_verdict, 'unknown')
        self.assertTrue(any('ingest failed' in line for line in logs.output))

    def test_ingest_query_budget(self):
        """Ingest for a returning caller stays within eleven queries once caches are warm, one of them the exchange lookup."""
        self.env['connect.caller.reputation']._get_or_create(WARM_NUMBER)
        self._channel(WARM_NUMBER)._caller_intel_ingest({'attestation': 'A'})
        channel = self._channel(WARM_NUMBER)
        self.env.flush_all()
        with self.assertQueryCount(11):
            channel._caller_intel_ingest({'attestation': 'A'})

    def test_missed_call_notice_names_reporters_and_escapes(self):
        """The missed-call notice lists who flagged the caller, with third-party text escaped."""
        rep = self.env['connect.caller.reputation']._get_or_create(SPAM_NUMBER)
        source = self.env.ref('connect_caller_intel.source_ftc_dnc')
        self.env['connect.caller.mark'].create([
            {'reputation_id': rep.id, 'source_id': source.id, 'reporter': 'FTC Do Not Call complaints',
             'external_ref': 'a', 'report_count': 12},
            {'reputation_id': rep.id, 'source_id': source.id, 'reporter': 'Evil <script>alert(1)</script>',
             'external_ref': 'b', 'report_count': 1},
        ])
        call = self._ring(SPAM_NUMBER, StirVerstat='TN-Validation-Passed-C')
        self.assertEqual(call.caller_verdict, 'likely_spam')
        call.register_call_post_message(
            call, subtype_xmlid='mail.mt_comment', subject='Missed', body='No-answer incoming call.')
        body = str(call.message_ids[:1].body)
        self.assertIn('FTC Do Not Call complaints', body)
        self.assertIn('Evil', body)
        self.assertNotIn('<script>', body)
        self.assertIn('No-answer incoming call.', body)

    def test_declined_call_keeps_the_ring_evidence_and_reads_the_reputation(self):
        """A declined inbound call keeps what the network presented, and shows the number's names and reports."""
        rep = self.env['connect.caller.reputation']._get_or_create(WARM_NUMBER)
        rep.write({'line_type': 'fixed', 'region': 'Shipshewana, IN', 'carrier_name': 'Brightspeed'})
        wikidata = self.env.ref('connect_caller_intel.source_wikidata')
        hint = self.env['connect.caller.identity'].create({
            'reputation_id': rep.id, 'source_id': wikidata.id, 'name': 'Shipshewana Hardware',
            'external_ref': 'Q1', 'attribution': 'Wikidata', 'confidence': 0.2})
        mark = self.env['connect.caller.mark'].create({
            'reputation_id': rep.id, 'source_id': self.env.ref('connect_caller_intel.source_ftc_dnc').id,
            'reporter': 'FTC Do Not Call complaints', 'external_ref': 'warm'})
        params = self._params(WARM_NUMBER, StirVerstat='TN-Validation-Passed-A', CallerName='SHIPSHEWANA HDW',
                              FromCity='SHIPSHEWANA', FromState='IN', FromCountry='US')
        Partner = type(self.env['res.partner'])
        with patch.object(Partner, 'get_partner_by_number', return_value=self.env['res.partner']):
            call = self.Call.browse(self.Call.on_call_status(params))
            self.Call.on_call_status(dict(params, CallStatus='no-answer'))
        self.assertEqual(call.status, 'no-answer')
        self.assertEqual(call.caller_attestation, 'A')
        self.assertEqual(call.caller_cnam, 'SHIPSHEWANA HDW')
        self.assertEqual(call.caller_region_reported, 'SHIPSHEWANA, IN, US')
        self.assertEqual(call.caller_reputation_id, rep)
        self.assertEqual(call.caller_line_type, 'fixed')
        self.assertEqual(call.caller_calling_from, rep.calling_from)
        self.assertIn('Brightspeed', call.caller_calling_from)
        self.assertEqual(call.caller_identity_ids, hint)
        self.assertEqual(call.caller_mark_ids, mark)

    def test_trusted_caller_notice_is_unchanged(self):
        """A trusted caller's missed-call notice carries no caller check line."""
        call = self._ring(TRUSTED_NUMBER, partner=self.partner, StirVerstat='TN-Validation-Passed-A')
        call.register_call_post_message(
            call, subtype_xmlid='mail.mt_comment', subject='Missed', body='No-answer incoming call.')
        self.assertNotIn('Caller check', str(call.message_ids[:1].body))

    def test_staff_report_buttons(self):
        """Mark spam adds a staff mark naming the user; not spam clears the active marks."""
        call = self._ring(SPAM_NUMBER, StirVerstat='TN-Validation-Passed-B')
        call.action_caller_mark_spam()
        marks = call.caller_reputation_id.mark_ids
        self.assertEqual(marks.source_id.code, 'staff')
        self.assertIn(self.env.user.name, marks.reporter)
        call.action_caller_mark_trusted()
        self.assertEqual(marks.state, 'cleared')
        self.assertEqual(marks.cleared_by, self.env.user)
