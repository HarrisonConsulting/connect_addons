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
        with patch.object(Environment, 'flush_all', side_effect=SerializationFailure()), \
                self.assertRaises(SerializationFailure):
            channel._caller_intel_ingest({'attestation': 'A'})
