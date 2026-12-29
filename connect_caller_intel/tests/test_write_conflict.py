from unittest.mock import patch

from psycopg2.errors import SerializationFailure

from odoo.api import Environment
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestWriteConflict(TransactionCase):
    """A concurrent-update conflict in pending writes must reach Odoo's request retry.

    Caller intel guards its own work with try/except around a flushing
    savepoint. The savepoint flushes before it opens, so without a flush ahead
    of the try a conflict in someone else's pending write was logged as a
    caller intel warning and left the transaction aborted (the VoiceTel
    callstatus webhook then returned 500).
    """

    def test_ingest_lets_a_flush_conflict_propagate(self):
        channel = self.env['connect.channel'].create({
            'sid': 'CAconflict0001', 'caller': '+14155552675', 'called': '+13125551234',
            'technical_direction': 'inbound', 'status': 'ringing'})
        # assertRaises flushes as it opens, so it opens before the conflict is in place.
        with self.assertRaises(SerializationFailure), \
                patch.object(Environment, 'flush_all', side_effect=SerializationFailure()):
            channel._caller_intel_ingest({'attestation': 'A'})

    def _channel(self):
        return self.env['connect.channel'].create({
            'sid': 'CAconflict0002', 'caller': '+14155552675', 'called': '+13125551234',
            'technical_direction': 'inbound', 'status': 'ringing'})

    def _reaches_the_request(self, model, method, run):
        with patch.object(type(self.env[model]), method, side_effect=SerializationFailure()), \
                self.assertRaises(SerializationFailure):
            run()

    def test_a_conflict_inside_the_ingest_propagates(self):
        channel = self._channel()
        for method in ('_caller_intel_assess', '_caller_intel_notify'):
            with self.subTest(method):
                self._reaches_the_request(
                    'connect.channel', method, lambda: channel._caller_intel_ingest({'attestation': 'A'}))

    def test_a_conflict_inside_the_enqueue_propagates(self):
        channel = self._channel()
        channel.caller_reputation_id = self.env['connect.caller.reputation'].create({'e164': '+14155552675'})
        self._reaches_the_request(
            'connect.caller.reputation', '_enqueue_stale_sources', channel._caller_intel_enqueue)

    def test_a_conflict_inside_the_snapshot_propagates(self):
        channel = self._channel()
        self._reaches_the_request(
            'connect.call', '_caller_intel_copy_snapshot',
            lambda: self.env['connect.call'].process_call_event(channel))

    def test_a_conflict_inside_the_missed_call_line_propagates(self):
        call = self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'no-answer', 'caller': '+14155552675', 'called': '+13125551234'})
        self._reaches_the_request(
            'connect.call', '_caller_intel_missed_line',
            lambda: call.register_call_post_message(call, subtype_xmlid='mail.mt_comment', body='Missed'))
