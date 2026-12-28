"""The health check: what it finds, who it tells, and that it tells once for each change."""
from unittest.mock import patch

from odoo.tests import new_test_user, tagged
from odoo.tools import html_escape

from ..models import config as config_module
from ..tools import words
from ..tools.client import ProviderError
from ..tools.policy import token, xml
from .call_case import CallCase

CONTACT = 'line@provider.invalid'
BASE = 'https://connect.invalid/route/'
OLD = 'https://old.invalid/route/'
GOOD = (200, 'text/xml; charset=utf-8', xml())


@tagged('post_install', '-at_install')
class TestProbe(CallCase):
    def setUp(self):
        super().setUp()
        self.admin = new_test_user(self.env, login='probe_admin', groups='base.group_user,connect.group_admin')
        self.config.provider_contact_email = CONTACT
        self.route = GOOD
        self.notified = []
        self.mailed = []
        self.fetched = []
        for active in (
                patch.object(config_module, 'fetch_route', lambda url: self.answer(url)),
                patch.object(type(self.config), '_script_base', lambda config: BASE),
                patch.object(type(self.env['mail.thread']), 'message_notify',
                             lambda model, **kwargs: self.notified.append(kwargs)),
                patch.object(type(self.env['mail.mail']), 'send', lambda mail, *args, **kwargs: self.mailed.append(mail))):
            active.start()
            self.addCleanup(active.stop)

    def answer(self, url):
        self.fetched.append(url)
        if isinstance(self.route, Exception):
            raise self.route
        return self.route

    def probe(self):
        self.env['connect.apidaze.config']._cron_probe()
        self.config.invalidate_recordset()

    def test_the_probe_alerts_once_on_a_change(self):
        self.probe()
        self.assertEqual(self.config.health_state, 'ok')
        self.assertTrue(self.config.health_checked_at)
        self.assertFalse(self.notified or self.mailed)
        self.route = (503, 'text/html', '<html>down</html>')
        self.probe()
        self.probe()
        self.assertEqual(self.config.health_state, 'route')
        self.assertEqual(len(self.notified), 1)
        self.assertEqual(len(self.mailed), 1)
        self.assertEqual(self.mailed[0].email_to, CONTACT)
        self.assertIn(self.admin.partner_id.id, self.notified[0]['partner_ids'])
        self.assertEqual(self.notified[0]['body'], html_escape(words.PROBE_WORDS['route'] % {'plan': self.config.name}))
        self.route = GOOD
        self.probe()
        self.probe()
        self.assertEqual(self.config.health_state, 'ok')
        self.assertEqual((len(self.notified), len(self.mailed)), (2, 2))

    def test_the_fetch_has_the_shape_of_a_bearer(self):
        """What is fetched is shaped as the carrier's address is, without being the line's bearer."""
        self.probe()
        fetched = self.fetched[-1]
        self.assertTrue(fetched.startswith(BASE))
        self.assertTrue(token(fetched[len(BASE):]))

    def test_the_check_reads_holding_no_lock_and_records_in_its_own_commit(self):
        inside, seen = [], []

        def transaction(model, fn):
            inside.append(True)
            try:
                return fn(model.env)
            finally:
                inside.pop()
                seen.append(self.config.health_state)

        def answer():
            self.assertFalse(inside, 'the address was fetched inside a commit that holds the plan')
            return GOOD

        def account(config):
            self.assertFalse(inside, 'the account was read inside a commit that holds the plan')
            return 'credentials', 'No.', ''
        with patch.object(type(self.intents), '_transaction', transaction), \
                patch.object(config_module, 'fetch_route', lambda url: answer()), \
                patch.object(type(self.config), '_read_account', account):
            self.probe()
        self.assertEqual(seen, ['account'])
        self.assertEqual((len(self.notified), len(self.mailed)), (1, 1))

    def test_an_html_answer_is_unhealthy(self):
        for bad in ((200, 'text/html', '<html>Bad gateway</html>'), (200, 'text/xml', '<document/>'),
                    (302, 'text/xml', xml()), ProviderError('unreachable')):
            self.route = bad
            self.assertFalse(self.config._probe_route(BASE), bad)
        self.route = GOOD
        self.assertTrue(self.config._probe_route(BASE))

    def test_a_copy_never_probes(self):
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', 'True')
        self.route = ProviderError('unreachable')
        self.probe()
        self.assertEqual(self.config.health_state, 'unknown')
        self.assertFalse(self.notified or self.mailed)

    def test_a_plan_with_calling_off_is_not_probed(self):
        self.config.dial_enabled = False
        self.probe()
        self.assertEqual(self.config.health_state, 'unknown')

    def test_an_account_problem_says_what_the_check_found(self):
        failing = patch.object(type(self.config), '_read_account', lambda config: ('credentials', 'No.', ''))
        with failing:
            self.probe()
        self.assertEqual(self.config.health_state, 'account')
        self.assertIn('No.', self.notified[0]['body'])

    def test_a_dead_older_address_is_not_ok_because_the_current_one_answers(self):
        held = lambda config: ('address', words.ACCOUNT_WORDS['address'], OLD)
        answers = {BASE: GOOD, OLD: (502, 'text/html', 'bad gateway')}
        with patch.object(type(self.config), '_read_account', held), \
                patch.object(config_module, 'fetch_route', lambda url: answers[url[:len(OLD)] if url.startswith(OLD) else BASE]):
            self.probe()
        self.assertEqual(self.config.health_state, 'route')
        self.assertEqual(len(self.notified), 1)

    def test_a_live_older_address_reads_as_an_older_address_once(self):
        held = lambda config: ('address', words.ACCOUNT_WORDS['address'], OLD)
        with patch.object(type(self.config), '_read_account', held):
            self.probe()
            self.probe()
        self.assertEqual([url[:len(OLD)] for url in self.fetched], [OLD, OLD])
        self.assertEqual(self.config.health_state, 'address')
        self.assertEqual(len(self.notified), 1)
        self.assertEqual(self.notified[0]['body'], html_escape(words.PROBE_WORDS['address'] % {'plan': self.config.name}))

    def test_the_current_address_is_fetched_when_the_carrier_holds_it(self):
        with patch.object(type(self.config), '_read_account', lambda config: ('ok', 'Fine.', BASE)):
            self.probe()
        self.assertEqual([url[:len(BASE)] for url in self.fetched], [BASE])
        self.assertEqual(self.config.health_state, 'ok')

    def test_a_call_the_history_gave_up_on_is_told_once_and_written_again_on_request(self):
        self.carrier()
        self.place()
        row = self.intent()
        row.write({'ledger_stuck': True, 'ledger_attempts': 6})
        self.probe()
        self.probe()
        self.assertEqual(self.config.health_state, 'ledger')
        self.assertEqual(len(self.notified), 1)
        self.config.action_retry_ledger()
        self.assertEqual((row.ledger_stuck, row.ledger_attempts), (False, 0))
        self.probe()
        self.assertEqual(self.config.health_state, 'ok')
