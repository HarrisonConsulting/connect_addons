from odoo.tests import tagged

from odoo.addons.connect_provisioning.models import brand as brand_module

from .common import EMAIL, FakeAdapter, ProvisioningCase, WEBSITE


@tagged('post_install', '-at_install')
class TestBrandPrefill(ProvisioningCase):

    def _defaults(self):
        Brand = self.env['connect.provisioning.brand']
        return Brand.default_get(list(Brand._fields))

    def test_prefill_from_the_company(self):
        defaults = self._defaults()
        self.assertEqual(defaults['company_name'], self.company.name)
        self.assertEqual(defaults['brand_name'], self.company.name)
        self.assertEqual(defaults['ein'], '12-3456789')
        self.assertEqual(defaults['phone'], '+13125550123')
        self.assertEqual(defaults['street'], '1 Main St')
        self.assertEqual(defaults['city'], 'Chicago')
        self.assertEqual(defaults['state'], 'IL')
        self.assertEqual(defaults['postal_code'], '60601')
        self.assertEqual(defaults['country'], 'US')
        self.assertEqual(defaults['email'], EMAIL)
        self.assertEqual(defaults['website'], WEBSITE)
        self.assertEqual(defaults['entity_type'], 'PRIVATE_PROFIT')
        self.assertNotIn('vertical', defaults)

    def test_the_brand_display_name_is_the_registry_display_name(self):
        brand = self.make_brand()
        self.assertEqual(brand.display_name, self.company.name)
        self.assertEqual(brand._registry_payload()['displayName'], self.company.name)

    def test_the_ein_is_formatted_or_left_empty(self):
        self.assertEqual(brand_module.normalise_ein('123456789'), '12-3456789')
        self.assertEqual(brand_module.normalise_ein('12-3456789'), '12-3456789')
        self.assertEqual(brand_module.normalise_ein('US123456789'), '')
        self.assertEqual(brand_module.normalise_ein(False), '')
        self.company.vat = 'BE0477472701'
        self.assertEqual(self._defaults().get('ein'), None)

    def test_the_phone_is_formatted_as_e164(self):
        self.assertEqual(brand_module.normalise_phone('(312) 555-0123'), '+13125550123')
        self.assertEqual(brand_module.normalise_phone('1 312 555 0123'), '+13125550123')
        self.assertEqual(brand_module.normalise_phone('+1 (312) 555-0123'), '+13125550123')
        self.assertEqual(brand_module.normalise_phone('555-0123'), '')
        self.assertEqual(brand_module.normalise_phone('+44 20 7183 8750'), '')
        self.assertEqual(brand_module.phone_npa('(312) 555-0123'), '312')

    def test_the_route_is_the_portal_unless_voicetel_is_ready(self):
        self.assertEqual(self._defaults()['registration_route'], 'provider_portal')
        with self.adapters(voicetel=FakeAdapter(capabilities={'ready': False})):
            self.assertEqual(self._defaults()['registration_route'], 'provider_portal')
        with self.adapters(voicetel=FakeAdapter()):
            self.assertEqual(self._defaults()['registration_route'], 'voicetel_csp')

    def test_a_company_without_an_ein_shows_the_missing_ein(self):
        """BR-02 asks for the EIN when the company holds none."""
        self.company.vat = False
        brand = self.env['connect.provisioning.brand'].create({
            'company_name': 'Acme', 'brand_name': 'Acme', 'vertical': 'TECHNOLOGY'})
        self.assertFalse(brand.ein)
        from odoo.addons.connect_provisioning.compliance import engine
        with self.pages(self.site_pages()):
            engine.evaluate(brand)
        finding = self.env['connect.provisioning.finding'].search([
            ('res_model', '=', brand._name), ('res_id', '=', brand.id), ('rule_code', '=', 'BR-02')])
        self.assertEqual(finding.state, 'open')

    def test_two_brands_without_an_ein_can_coexist(self):
        first = self.make_brand(ein='', entity_type='SOLE_PROPRIETOR')
        second = self.make_brand(ein='', entity_type='SOLE_PROPRIETOR')
        self.assertNotEqual(first, second)

    def test_the_verticals_are_the_registry_enum(self):
        values = [value for value, _label in self.env['connect.provisioning.brand']._fields['vertical'].selection]
        self.assertEqual(len(values), 23)
        for expected in ('PROFESSIONAL', 'TECHNOLOGY', 'REAL_ESTATE', 'NGO', 'COMMUNICATION'):
            self.assertIn(expected, values)

    def test_the_registry_payload_uses_registry_names(self):
        payload = self.make_brand(vertical='TECHNOLOGY')._registry_payload()
        self.assertEqual(payload['entityType'], 'PRIVATE_PROFIT')
        self.assertEqual(payload['ein'], '12-3456789')
        self.assertEqual(payload['postalCode'], '60601')
        self.assertEqual(payload['vertical'], 'TECHNOLOGY')
        self.assertNotIn('stockSymbol', payload)
