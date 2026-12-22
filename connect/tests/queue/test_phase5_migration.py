# -*- coding: utf-8 -*-
"""Multi-channel migration tests.

Verifies the per-(agent, channel) single-open-offer invariant is in
place on the live schema and that the old single-agent form is gone.
The invariant is a partial UNIQUE INDEX (plain btree, no btree_gist),
so it lives in pg_indexes rather than pg_constraint.
"""

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPhase5Migration(TransactionCase):

    def test_per_channel_unique_index_present(self):
        """One open offer per (agent_id, channel) must be enforced."""
        self.env.cr.execute(
            "SELECT indexdef FROM pg_indexes "
            "WHERE tablename = 'connect_task_reservation'")
        defs = [row[0] for row in self.env.cr.fetchall()]
        self.assertTrue(
            any('UNIQUE INDEX' in d
                and 'agent_id, channel' in d
                and 'offered' in d
                for d in defs),
            f'No per-(agent, channel) unique index found: {defs}')

    def test_old_constraint_dropped(self):
        """The single-agent form of the invariant must NOT survive.

        It shipped as an EXCLUDE constraint; either form (constraint or
        index) that keys on agent_id alone would forbid an agent holding
        a voice offer and a chat offer at the same time.
        """
        self.env.cr.execute(
            "SELECT c.conname, pg_get_constraintdef(c.oid) "
            "FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid "
            "WHERE t.relname = 'connect_task_reservation' "
            "  AND c.contype = 'x'")
        for _name, cdef in self.env.cr.fetchall():
            if 'agent_id WITH' in cdef and 'channel WITH' not in cdef:
                self.fail(
                    f'Single-agent EXCLUDE still present: {cdef}')
        self.env.cr.execute(
            "SELECT indexdef FROM pg_indexes "
            "WHERE tablename = 'connect_task_reservation'")
        for (idef,) in self.env.cr.fetchall():
            if ('UNIQUE INDEX' in idef
                    and '(agent_id)' in idef
                    and 'channel' not in idef):
                self.fail(
                    f'Single-agent unique index still present: {idef}')

    def test_channel_column_present(self):
        self.env.cr.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name='connect_task_reservation' "
            "  AND column_name='channel'")
        self.assertTrue(self.env.cr.fetchone(),
                        'channel column missing on connect_task_reservation')
