# -*- coding: utf-8 -*-

from odoo.tests import TransactionCase, tagged
from odoo.exceptions import ValidationError


@tagged('post_install', '-at_install')
class TestManagePartnerCalloutWizard(TransactionCase):
    """Tests for the connect.manage_partner_callout_wizard transient model."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.callout = cls.env['connect.callout'].create({
            'name': 'Wizard Test Campaign',
        })
        cls.partner_phone = cls.env['res.partner'].create({
            'name': 'Partner With Phone',
            'phone': '+15551001001',
        })
        cls.partner_mobile = cls.env['res.partner'].create({
            'name': 'Partner With Mobile',
            'mobile': '+15551001002',
        })
        cls.partner_both = cls.env['res.partner'].create({
            'name': 'Partner With Both',
            'phone': '+15551001003',
            'mobile': '+15551001004',
        })
        cls.partner_no_phone = cls.env['res.partner'].create({
            'name': 'Partner No Phone',
        })

    def test_add_partner_with_phone(self):
        """Test adding a partner with only a phone number creates one contact."""
        wizard = self.env['connect.manage_partner_callout_wizard'].with_context(
            active_ids=[self.partner_phone.id],
        ).create({
            'callout': self.callout.id,
            'action': 'add',
        })
        wizard.submit()
        contacts = self.env['connect.callout_contact'].search([
            ('callout', '=', self.callout.id),
            ('partner', '=', self.partner_phone.id),
        ])
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts.phone_number, '+15551001001')

    def test_add_partner_with_mobile(self):
        """Test adding a partner with only a mobile number creates one contact."""
        wizard = self.env['connect.manage_partner_callout_wizard'].with_context(
            active_ids=[self.partner_mobile.id],
        ).create({
            'callout': self.callout.id,
            'action': 'add',
        })
        wizard.submit()
        contacts = self.env['connect.callout_contact'].search([
            ('callout', '=', self.callout.id),
            ('partner', '=', self.partner_mobile.id),
        ])
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts.phone_number, '+15551001002')

    def test_add_partner_with_both_numbers(self):
        """Test adding a partner with phone and mobile creates two contacts."""
        wizard = self.env['connect.manage_partner_callout_wizard'].with_context(
            active_ids=[self.partner_both.id],
        ).create({
            'callout': self.callout.id,
            'action': 'add',
        })
        wizard.submit()
        contacts = self.env['connect.callout_contact'].search([
            ('callout', '=', self.callout.id),
            ('partner', '=', self.partner_both.id),
        ])
        self.assertEqual(len(contacts), 2)
        phone_numbers = contacts.mapped('phone_number')
        self.assertIn('+15551001003', phone_numbers)
        self.assertIn('+15551001004', phone_numbers)

    def test_add_partner_with_no_phone(self):
        """Test adding a partner with no phone or mobile creates no contacts."""
        wizard = self.env['connect.manage_partner_callout_wizard'].with_context(
            active_ids=[self.partner_no_phone.id],
        ).create({
            'callout': self.callout.id,
            'action': 'add',
        })
        wizard.submit()
        contacts = self.env['connect.callout_contact'].search([
            ('callout', '=', self.callout.id),
            ('partner', '=', self.partner_no_phone.id),
        ])
        self.assertFalse(contacts)

    def test_add_multiple_partners(self):
        """Test adding multiple partners at once."""
        wizard = self.env['connect.manage_partner_callout_wizard'].with_context(
            active_ids=[self.partner_phone.id, self.partner_mobile.id],
        ).create({
            'callout': self.callout.id,
            'action': 'add',
        })
        wizard.submit()
        contacts = self.env['connect.callout_contact'].search([
            ('callout', '=', self.callout.id),
            ('partner', 'in', [self.partner_phone.id, self.partner_mobile.id]),
        ])
        self.assertEqual(len(contacts), 2)

    def test_remove_partners_from_callout(self):
        """Test removing partners deletes their contacts from the callout."""
        # First add contacts
        self.env['connect.callout_contact'].create([
            {
                'callout': self.callout.id,
                'phone_number': '+15551001001',
                'partner': self.partner_phone.id,
            },
            {
                'callout': self.callout.id,
                'phone_number': '+15551001002',
                'partner': self.partner_mobile.id,
            },
        ])
        wizard = self.env['connect.manage_partner_callout_wizard'].with_context(
            active_ids=[self.partner_phone.id, self.partner_mobile.id],
        ).create({
            'callout': self.callout.id,
            'action': 'remove',
        })
        wizard.submit()
        contacts = self.env['connect.callout_contact'].search([
            ('callout', '=', self.callout.id),
            ('partner', 'in', [self.partner_phone.id, self.partner_mobile.id]),
        ])
        self.assertFalse(contacts)

    def test_remove_only_from_specified_callout(self):
        """Test that remove only deletes contacts from the specified callout, not others."""
        other_callout = self.env['connect.callout'].create({'name': 'Other Campaign'})
        self.env['connect.callout_contact'].create([
            {
                'callout': self.callout.id,
                'phone_number': '+15551001001',
                'partner': self.partner_phone.id,
            },
            {
                'callout': other_callout.id,
                'phone_number': '+15551001001',
                'partner': self.partner_phone.id,
            },
        ])
        wizard = self.env['connect.manage_partner_callout_wizard'].with_context(
            active_ids=[self.partner_phone.id],
        ).create({
            'callout': self.callout.id,
            'action': 'remove',
        })
        wizard.submit()
        # Contact on original callout should be removed
        contacts_main = self.env['connect.callout_contact'].search([
            ('callout', '=', self.callout.id),
            ('partner', '=', self.partner_phone.id),
        ])
        self.assertFalse(contacts_main)
        # Contact on other callout should remain
        contacts_other = self.env['connect.callout_contact'].search([
            ('callout', '=', other_callout.id),
            ('partner', '=', self.partner_phone.id),
        ])
        self.assertTrue(contacts_other)

    def test_submit_without_callout_raises_error(self):
        """Test that submitting the wizard without selecting a callout raises ValidationError."""
        wizard = self.env['connect.manage_partner_callout_wizard'].with_context(
            active_ids=[self.partner_phone.id],
        ).create({
            'action': 'add',
        })
        with self.assertRaises(ValidationError):
            wizard.submit()

    def test_default_get_add_action(self):
        """Test default_get populates available_callouts with all callouts for 'add' action."""
        wizard = self.env['connect.manage_partner_callout_wizard'].with_context(
            active_ids=[self.partner_phone.id],
            default_action='add',
        ).create({})
        self.assertIn(self.callout, wizard.available_callouts)

    def test_default_get_remove_action(self):
        """Test default_get populates available_callouts with only relevant callouts for 'remove' action."""
        self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551001001',
            'partner': self.partner_phone.id,
        })
        other_callout = self.env['connect.callout'].create({'name': 'Irrelevant Campaign'})
        wizard = self.env['connect.manage_partner_callout_wizard'].with_context(
            active_ids=[self.partner_phone.id],
            default_action='remove',
        ).create({})
        self.assertIn(self.callout, wizard.available_callouts)
        self.assertNotIn(other_callout, wizard.available_callouts)
