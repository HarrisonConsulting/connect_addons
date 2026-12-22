"""Masking, and the one keyed digest a deck keeps of a phone. Every number and name here is invented."""
import hashlib

from odoo.tests import BaseCase, TransactionCase, tagged
from odoo.tools import hmac
from odoo.tools.misc import file_open

from ..tools.privacy import last4, sip_shown

PHONE = '+12025550101'
SIP = 'seat5073@sip.connect.invalid'


@tagged('post_install', '-at_install')
class TestMasking(BaseCase):
    def test_a_sip_address_is_whole_unless_its_user_part_is_a_phone_number(self):
        self.assertEqual(sip_shown('seat5073@sip.connect.invalid'), 'seat5073@sip.connect.invalid')
        self.assertEqual(sip_shown('5073@sip.connect.invalid'), '5073@sip.connect.invalid')
        self.assertEqual(sip_shown('17035550143@sip.connect.invalid'), '•••• 0143@sip.connect.invalid')
        self.assertEqual(sip_shown('+17035550143@sip.connect.invalid'), '•••• 0143@sip.connect.invalid')
        self.assertNotIn('7034', sip_shown('17035550143@sip.connect.invalid'))
        self.assertEqual(sip_shown(None), None)

    def test_the_last_four_digits_and_nothing_else(self):
        self.assertEqual(last4('+12025550123'), '•••• 0123')
        self.assertEqual(last4('2025550123'), '•••• 0123')
        self.assertEqual(last4('(202) 555-0123'), '•••• 0123')
        self.assertEqual(last4('55501'), '•••• 5501')
        self.assertEqual(last4('0123'), '••••')
        self.assertEqual(last4('12'), '••••')
        for empty in (None, '', 'no digits', 12025550123, False):
            self.assertEqual(last4(empty), '')
        self.assertNotIn('2025', last4('+12025550123'))


@tagged('post_install', '-at_install')
class TestDeckFingerprint(TransactionCase):
    def keyed(self, value, scope='connect_apidaze.deck'):
        return hmac(self.env(su=True), scope, value)

    def test_a_phone_is_kept_only_as_a_keyed_digest(self):
        digest = self.keyed(SIP)
        self.assertRegex(digest, r'^[0-9a-f]{64}$')
        self.assertEqual(digest, self.keyed(SIP))
        self.assertNotEqual(digest, hashlib.sha256(SIP.encode()).hexdigest())
        self.assertNotEqual(digest, self.keyed(SIP, 'another.scope'))
        self.assertNotEqual(digest, self.keyed(PHONE))

    def test_the_key_is_the_databases_own_and_no_table_of_this_module_holds_one(self):
        self.env.cr.execute("SELECT to_regclass('connect_apidaze_secret')")
        self.assertIsNone(self.env.cr.fetchone()[0])
        self.assertNotIn('connect.apidaze.privacy', self.env.registry)

    def test_neutralize_runs_on_a_database_with_no_key_table(self):
        with file_open('connect_apidaze/data/neutralize.sql') as sql:
            self.env.flush_all()
            self.env.cr.execute(sql.read())
        self.env.cr.execute("SELECT to_regclass('connect_apidaze_secret')")
        self.assertIsNone(self.env.cr.fetchone()[0])
