# -*- coding: utf-8 -*-
import hashlib

import psycopg2

from odoo.exceptions import AccessError, UserError
from odoo.service.model import get_public_method
from odoo.tests import tagged
from odoo.tools import mute_logger

from ..tools.contact_contract import canonical_json
from .common_contact import ContactCommon


@tagged('post_install', '-at_install')
class TestContactLedger(ContactCommon):

    def _decision(self):
        return self.env['connect.contact.decision'].sudo().browse(
            self.gate._decide(self.request())['decision_id'])

    def test_decide_is_refused_over_rpc(self):
        for name in ('decide', '_decide'):
            try:
                get_public_method(self.gate, name)
            except (AccessError, AttributeError):
                continue
            self.fail('%s can be called over RPC' % name)

    def test_orm_writes_refused(self):
        row = self._decision()
        with self.assertRaises(UserError):
            self.env['connect.contact.decision'].sudo().create({'company_id': 1})
        with self.assertRaises(UserError):
            row.write({'verdict': 'deny'})
        with self.assertRaises(UserError):
            row.unlink()

    @mute_logger('odoo.sql_db')
    def test_hashed_update_refused(self):
        row = self._decision()
        self.env.flush_all()
        with self.assertRaises(psycopg2.Error), self.env.cr.savepoint():
            self.env.cr.execute("UPDATE connect_contact_decision SET verdict = 'deny' WHERE id = %s", [row.id])
        with self.assertRaises(psycopg2.Error), self.env.cr.savepoint():
            self.env.cr.execute('DELETE FROM connect_contact_decision WHERE id = %s', [row.id])

    @mute_logger('odoo.sql_db')
    def test_seal_cron_chains_unsealed_rows(self):
        first, second = self._decision(), self._decision()
        self.env.flush_all()
        self.gate._cron_seal_ledger()
        self.env.invalidate_all()
        self.assertTrue(first.chain_seq and second.chain_seq)
        self.assertEqual(second.chain_seq, first.chain_seq + 1)
        self.assertEqual(second.prev_hash, first.row_hash)
        hashed = type(first)._ledger_hashed_fields
        self.env.cr.execute(
            'SELECT %s FROM connect_contact_decision WHERE id = %%s' % ', '.join(hashed), [second.id])
        body = canonical_json(self.env.cr.dictfetchone())
        self.assertEqual(second.row_hash, hashlib.sha256((first.row_hash + body).encode()).hexdigest())
        with self.assertRaises(psycopg2.Error), self.env.cr.savepoint():
            self.env.cr.execute('UPDATE connect_contact_decision SET row_hash = %s WHERE id = %s', ['x', first.id])
