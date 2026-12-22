# -*- coding: utf-8 -*-
import contextlib
from unittest.mock import patch

import psycopg2

from odoo.tests import tagged
from odoo.tools import mute_logger

from ..models import contact_gate
from ..tools.contact_contract import AI_STAGES, ENFORCED_BY_DEFAULT, ContactRefused, Hit
from .common_contact import ContactCommon
from .test_contact_invariant import FakeIapApi

NUMBER = '+12025550301'
REVOKED = '+12025550302'


@tagged('post_install', '-at_install')
class TestContactFaults(ContactCommon):

    def _gate_class(self):
        return type(self.gate)

    def _broken_sql(self, *args, **kwargs):
        self.env.cr.execute('SELECT * FROM connect_contact_no_such_table')

    def _queued_sms(self):
        FakeIapApi.sent = []
        return self.env['sms.sms'].sudo().create({'number': NUMBER, 'body': 'Hello'})

    def _assert_caller_transaction_usable(self, partner):
        partner.write({'name': 'After the gate'})
        self.env.flush_all()
        self.env.cr.execute('SELECT name FROM res_partner WHERE id = %s', [partner.id])
        self.assertEqual(self.env.cr.fetchone()[0], 'After the gate')

    def _gate_error_stages(self, row):
        return {h['detail'].get('stage') for h in row.detail['hits'] if h['code'] == 'gate_error'}

    def _state_fault_in(self, *classes):
        """A ``_state`` whose read fails for ``classes`` and reads the rest."""
        Enforcement = self.env['connect.contact.enforcement'].sudo()

        def state(company_id, deny_class):
            if deny_class in classes:
                self._broken_sql()
            return Enforcement._state(company_id, deny_class)

        return patch.object(self._gate_class(), '_state', side_effect=state)

    @contextlib.contextmanager
    def _honoured_revocation(self):
        def reader(env, request, subject):
            return {'revocation_id': 0, 'keyword': 'stop'} if request.e164 == REVOKED else None

        with self.honour('test_state_fault', ('honoured_origin',), ('sms',), reader, source='test'):
            yield

    @mute_logger('odoo.sql_db')
    def test_pre_stage_faults_are_observed_and_the_sms_sends(self):
        partner = self.env['res.partner'].create({'name': 'Before the gate'})
        sms = self._queued_sms()
        Map = type(self.env['connect.contact.category_map'])
        observed = set(contact_gate.ACTIVE_STAGES) - ENFORCED_BY_DEFAULT - set(AI_STAGES)
        with self._state_fault_in(*observed), \
                patch.object(Map, '_resolve', side_effect=self._broken_sql), \
                patch.object(self._gate_class(), '_sms_sender', side_effect=self._broken_sql), \
                self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR'):
            sms._send_with_api(FakeIapApi(self.env), unlink_sent=False)
        self.assertEqual(FakeIapApi.sent, [sms.uuid])
        row = self.decisions(origin_key='iap')[-1]
        self.assertEqual((row.verdict, row.would_verdict, row.code, row.enforced),
                         ('allow', 'deny', 'gate_error', False))
        self.assertLessEqual({'category', 'sms_source', *observed}, self._gate_error_stages(row))
        self._assert_caller_transaction_usable(partner)

    @mute_logger('odoo.sql_db')
    def test_safety_state_read_fault_refuses_and_keeps_caller_transaction_usable(self):
        partner = self.env['res.partner'].create({'name': 'Before the gate'})
        sms = self._queued_sms()
        with self._state_fault_in('safety'), \
                self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR'):
            sms._send_with_api(FakeIapApi(self.env), unlink_sent=False)
        self.assertEqual(FakeIapApi.sent, [])
        row = self.decisions(origin_key='iap')[-1]
        self.assertEqual((row.verdict, row.code, row.deny_class, row.enforced),
                         ('deny', 'gate_error', 'safety', True))
        self.assertIn('safety', self._gate_error_stages(row))
        self._assert_caller_transaction_usable(partner)

    @mute_logger('odoo.sql_db')
    def test_fcc_revocation_state_read_fault_refuses_an_honoured_revocation_only(self):
        with self._honoured_revocation(), self._state_fault_in('fcc_revocation'), \
                self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR'):
            refused = self.refusal(
                self.gate._decide, self.request(origin='honoured_origin', to=REVOKED), raising=True)
            call = self.gate._decide(self.request(origin='honoured_origin', channel='call', to=REVOKED))
            other = self.gate._decide(self.request(origin='iap', to=REVOKED))
        self.assertEqual((refused['code'], refused['deny_class'], refused['enforced']),
                         ('gate_error', 'fcc_revocation', True))
        self.assertIn(('recipient_opted_out', 'fcc_revocation'), self.hits(refused))
        row = self.decisions(id=refused['decision_id'])
        self.assertIn('fcc_revocation', self._gate_error_stages(row))
        for decision in (call, other):
            self.assertEqual(decision['verdict'], 'allow')
            self.assertNotIn(('gate_error', 'fcc_revocation'), self.hits(decision))

    def test_honour_input_fault_refuses_only_on_honoured_paths(self):
        with self._honoured_revocation(), \
                patch.object(self._gate_class(), '_commitment_key', side_effect=RuntimeError('key unreadable')), \
                self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR'):
            with self.assertRaises(ContactRefused) as caught:
                self.gate._decide(self.request(origin='honoured_origin', to=NUMBER), raising=True)
            other = self.gate._decide(self.request(origin='iap', to=NUMBER))
        refused = caught.exception.decision
        self.assertEqual((refused['code'], refused['deny_class'], refused['enforced']),
                         ('gate_error', 'fcc_revocation', True))
        self.assertEqual((other['verdict'], other['enforced']), ('allow', False))
        self.assertIn(('gate_error', False), self.hits(other))

    def test_lock_timeout_read_fault_is_observed_and_the_sms_sends(self):
        sms = self._queued_sms()
        fault = psycopg2.errors.LockNotAvailable('lock timeout')
        with patch.object(contact_gate, 'saved_lock_timeout', side_effect=fault), \
                self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR'):
            sms._send_with_api(FakeIapApi(self.env), unlink_sent=False)
        self.assertEqual(FakeIapApi.sent, [sms.uuid])
        row = self.decisions(origin_key='iap')[-1]
        self.assertEqual((row.verdict, row.enforced), ('allow', False))
        self.assertIn('lock_timeout', self._gate_error_stages(row))

    @mute_logger('odoo.sql_db')
    def test_enforced_refusal_stands_under_pre_stage_faults(self):
        sms = self._queued_sms()
        Map = type(self.env['connect.contact.category_map'])
        with self.kill_switch(), \
                patch.object(Map, '_resolve', side_effect=self._broken_sql), \
                patch.object(self._gate_class(), '_sms_sender', side_effect=self._broken_sql), \
                self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR'):
            sms._send_with_api(FakeIapApi(self.env), unlink_sent=False)
        self.assertEqual(FakeIapApi.sent, [])
        self.assertEqual((sms.state, sms.failure_type), ('error', 'sms_contact_refused'))
        row = self.decisions(origin_key='iap')[-1]
        self.assertEqual((row.verdict, row.code, row.enforced), ('deny', 'kill_switch', True))

    def test_observed_stage_fault_logs_and_allows(self):
        with patch.object(self._gate_class(), '_stage_coverage', side_effect=RuntimeError('boom')), \
                self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR') as logs:
            decision = self.gate._decide(self.request())
        self.assertEqual(decision['verdict'], 'allow')
        self.assertEqual(decision['would_verdict'], 'deny')
        self.assertEqual(decision['code'], 'gate_error')
        self.assertEqual(decision['deny_class'], 'coverage')
        self.assertFalse(decision['enforced'])
        self.assertIn('coverage', logs.output[0])

    @mute_logger('odoo.sql_db')
    def test_sql_fault_in_observed_stage_keeps_caller_transaction_usable(self):
        cr = self.env.cr

        def broken(*args, **kwargs):
            cr.execute('SELECT * FROM connect_contact_no_such_table')

        partner = self.env['res.partner'].create({'name': 'Before the gate'})
        with patch.object(self._gate_class(), '_stage_category', side_effect=broken), \
                self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR'):
            decision = self.gate._decide(self.request())
        self.assertEqual(decision['verdict'], 'allow')
        self.assertIn(('gate_error', 'category'), self.hits(decision))
        partner.write({'name': 'After the gate'})
        self.env.flush_all()
        cr.execute('SELECT name FROM res_partner WHERE id = %s', [partner.id])
        self.assertEqual(cr.fetchone()[0], 'After the gate')
        self.assertTrue(self.decisions(id=decision['decision_id']))

    def test_lock_timeout_restored_after_gate(self):
        cr = self.env.cr
        cr.execute("SELECT set_config('lock_timeout', '7s', true)")
        self.gate._decide(self.request())
        cr.execute("SELECT current_setting('lock_timeout')")
        self.assertEqual(cr.fetchone()[0], '7s')

        def lock_fault(*args, **kwargs):
            raise psycopg2.errors.LockNotAvailable('lock timeout')

        with patch.object(self._gate_class(), '_stage_content', side_effect=lock_fault), \
                self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR'):
            self.gate._decide(self.request())
        cr.execute("SELECT current_setting('lock_timeout')")
        self.assertEqual(cr.fetchone()[0], '7s')

    def test_fcc_revocation_fault_denies_only_on_honoured_paths(self):
        def reader(env, request, subject):
            raise RuntimeError('honour source unreadable')

        with self.honour('test_fault', ('honoured_origin',), ('sms',), reader), \
                self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR'):
            with self.assertRaises(ContactRefused) as caught:
                self.gate._decide(self.request(origin='honoured_origin'), raising=True)
            other = self.gate._decide(self.request(origin='iap'))
            call = self.gate._decide(self.request(origin='honoured_origin', channel='call'))
        refused = caught.exception.decision
        self.assertEqual((refused['code'], refused['deny_class']), ('gate_error', 'fcc_revocation'))
        self.assertTrue(refused['enforced'])
        self.assertEqual(other['verdict'], 'allow')
        self.assertNotEqual(other['code'], 'gate_error')
        self.assertEqual(call['verdict'], 'allow')

    def test_unregistered_code_takes_its_stage_class(self):
        with patch.object(self._gate_class(), '_stage_category', return_value=[Hit('no_such_code')]):
            with self.assertRaises(AssertionError):
                self.gate._decide(self.request())
            with self.no_unregistered_raise():
                decision = self.gate._decide(self.request())
        self.assertEqual(decision['verdict'], 'allow')
        self.assertIn(('gate_error', 'category'), self.hits(decision))
        row = self.decisions(id=decision['decision_id'])
        unregistered = [h for h in row.detail['hits'] if h['detail'].get('unregistered_code')]
        self.assertEqual(unregistered[0]['detail']['unregistered_code'], 'no_such_code')

    def test_decision_write_failure_on_allow_allows_and_logs_error(self):
        Decision = type(self.env['connect.contact.decision'])
        with patch.object(Decision, '_append', side_effect=psycopg2.errors.SerializationFailure('busy')), \
                self.assertLogs('odoo.addons.connect.models.contact_gate', level='ERROR'):
            decision = self.gate._decide(self.request())
        self.assertEqual(decision['verdict'], 'allow')
        self.assertEqual(decision['decision_id'], 0)

    def test_enforced_refusal_on_committed_cursor_with_timeouts(self):
        opened = []
        real_cursor = self.env.registry.cursor

        def cursor(*args, **kwargs):
            cr = real_cursor(*args, **kwargs)
            opened.append(cr)
            return cr

        # A plain try: assertRaises rolls back a savepoint, and with it the
        # cursor's transaction-local timeouts this test reads.
        with self.kill_switch(), patch.object(self.env.registry, 'cursor', cursor):
            try:
                self.gate._decide(self.request(), raising=True)
            except ContactRefused as refusal:
                decision = refusal.decision
            else:
                self.fail('the kill switch did not refuse')
        self.assertEqual(len(opened), 1)
        self.assertEqual((decision['code'], decision['verdict']), ('kill_switch', 'deny'))
        self.assertTrue(decision['decision_id'])
        self.env.cr.execute("SELECT current_setting('statement_timeout'), current_setting('lock_timeout')")
        self.assertEqual(self.env.cr.fetchone(), ('2s', '200ms'))
