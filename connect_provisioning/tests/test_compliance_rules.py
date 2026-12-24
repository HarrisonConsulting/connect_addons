from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from odoo.addons.connect_provisioning.compliance import engine, rules

from .common import EMAIL, EXTRA_FAILING, FAILING, ProvisioningCase, RuleFixture


@tagged('post_install', '-at_install')
class TestComplianceRules(ProvisioningCase):

    def test_every_rule_has_a_code_severity_and_source(self):
        for rule in rules.RULES:
            self.assertRegex(rule.code, r'^[A-Z]{2}-\d{2}$')
            self.assertIn(rule.severity, ('block', 'warn'))
            self.assertIn(rule.applies_to, ('brand', 'campaign', 'page', 'opt_in_form', 'number_request'))
            self.assertTrue(rule.source, rule.code)
        self.assertEqual(len({rule.code for rule in rules.RULES}), len(rules.RULES))

    def test_every_rule_has_a_failing_fixture(self):
        self.assertEqual(set(FAILING), {rule.code for rule in rules.RULES})

    def test_every_rule_passes_the_good_fixture(self):
        for rule in rules.RULES:
            with self.subTest(rule=rule.code):
                self.assertEqual(RuleFixture().evaluate(rule), [])

    def test_every_rule_fails_its_failing_fixture(self):
        for rule in rules.RULES:
            with self.subTest(rule=rule.code):
                fixture = RuleFixture()
                FAILING[rule.code](fixture)
                self.assertTrue(fixture.evaluate(rule), '%s did not fail its fixture' % rule.code)
            for index, mutate in enumerate(EXTRA_FAILING.get(rule.code, ())):
                with self.subTest(rule=rule.code, extra=index):
                    fixture = RuleFixture()
                    mutate(fixture)
                    self.assertTrue(fixture.evaluate(rule), '%s did not fail extra fixture %d' % (rule.code, index))

    def test_a_blocking_rule_names_the_severity_the_contract_gives(self):
        severities = {rule.code: rule.severity for rule in rules.RULES}
        for code in ('BR-06', 'BR-09', 'BR-11', 'CP-18', 'CP-21', 'CP-24', 'PG-03', 'PG-04', 'OF-05', 'NR-07'):
            self.assertEqual(severities[code], 'warn', code)
        for code in ('BR-05', 'CR-01', 'CP-07', 'PG-02', 'TM-04', 'OF-03', 'NR-04', 'NR-05'):
            self.assertEqual(severities[code], 'block', code)

    def _findings(self, record, code=None):
        domain = [('res_model', '=', record._name), ('res_id', '=', record.id)]
        if code:
            domain.append(('rule_code', '=', code))
        return self.env['connect.provisioning.finding'].search(domain)

    def test_engine_stores_one_finding_per_rule_and_record(self):
        brand = self.make_brand(email='owner@gmail.com')
        with self.pages(self.site_pages()):
            engine.evaluate(brand)
            engine.evaluate(brand)
        finding = self._findings(brand, 'BR-06')
        self.assertEqual(len(finding), 1)
        self.assertEqual((finding.severity, finding.state), ('warn', 'open'))
        self.assertEqual(finding.company_id, self.company)
        self.assertTrue(finding.source)

    def test_a_passing_rule_resolves_its_finding(self):
        brand = self.make_brand(email='owner@gmail.com')
        with self.pages(self.site_pages()):
            engine.evaluate(brand)
            finding = self._findings(brand, 'BR-06')
            brand.email = EMAIL
            engine.evaluate(brand)
        self.assertEqual(finding.state, 'resolved')

    def test_warn_acceptance_needs_a_manager_and_a_reason(self):
        brand = self.make_brand(email='owner@gmail.com')
        with self.pages(self.site_pages()):
            engine.evaluate(brand)
        finding = self._findings(brand, 'BR-06')
        with self.assertRaises(AccessError):
            finding.with_user(self.user)._accept('Shared mailbox.')
        with self.assertRaises(UserError):
            finding.with_user(self.manager)._accept('   ')
        finding.with_user(self.manager)._accept('Shared mailbox.')
        self.assertEqual((finding.state, finding.accepted_by, finding.accepted_reason),
                         ('accepted', self.manager, 'Shared mailbox.'))

    def test_acceptance_holds_only_while_the_message_is_unchanged(self):
        brand = self.make_brand(email='owner@gmail.com')
        with self.pages(self.site_pages()):
            engine.evaluate(brand)
            finding = self._findings(brand, 'BR-06')
            finding.with_user(self.manager)._accept('Shared mailbox.')
            engine.evaluate(brand)
            self.assertEqual(finding.state, 'accepted')
            brand.email = 'matt@harrison.org'
            engine.evaluate(brand)
        self.assertEqual(finding.state, 'open')
        self.assertFalse(finding.accepted_by)

    def test_a_block_cannot_be_accepted(self):
        brand = self.make_brand(attest_actual_sender=False)
        with self.pages(self.site_pages()):
            engine.evaluate(brand)
        finding = self._findings(brand, 'BR-08')
        self.assertEqual(finding.severity, 'block')
        with self.assertRaises(UserError):
            finding.with_user(self.manager)._accept('Please.')

    def test_accept_wizard_records_the_reason(self):
        brand = self.make_brand(email='owner@gmail.com')
        with self.pages(self.site_pages()):
            engine.evaluate(brand)
        finding = self._findings(brand, 'BR-06')
        wizard = self.env['connect.provisioning.finding.accept.wizard'].with_user(self.manager).create({
            'finding_id': finding.id, 'reason': 'Shared mailbox.'})
        wizard.action_accept()
        self.assertEqual(finding.state, 'accepted')

    def test_changing_a_reviewed_input_resets_accepted_warnings(self):
        with self.adapters(voicetel=self.fake()):
            brand = self.make_brand(registry_state='draft', email='owner@gmail.com')
            with self.pages(self.site_pages()):
                request = self.make_request(action='brand_submit', brand_id=brand.id, price_estimate=5.0)
                request.action_review()
                self.accept_warns(request)
                self.assertFalse(request._plan_findings().filtered(lambda f: f.state == 'open' and f.severity == 'warn'))
                brand.phone = '+13125550100'
        self.assertEqual(request.state, 'draft')
        self.assertTrue(self._findings(brand).filtered(lambda f: f.state == 'open'))

    def fake(self):
        from .common import FakeAdapter
        return FakeAdapter()
