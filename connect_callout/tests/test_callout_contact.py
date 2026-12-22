# -*- coding: utf-8 -*-

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestCalloutContact(TransactionCase):
    """Tests for the connect.callout_contact model."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.callout = cls.env['connect.callout'].create({
            'name': 'Contact Test Campaign',
        })

    def test_contact_creation_defaults(self):
        """Test that a contact is created with correct default values."""
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110000',
        })
        self.assertEqual(contact.status, 'queued')
        self.assertEqual(contact.dial_attempts, 1)
        self.assertEqual(contact.current_attempt, 0)
        self.assertFalse(contact.skip)
        self.assertFalse(contact.validate_answer)
        self.assertFalse(contact.call_sid)
        self.assertFalse(contact.choice_digits)
        self.assertEqual(contact.call_duration, 0)

    def test_contact_with_partner(self):
        """Test creating a contact linked to a res.partner."""
        partner = self.env['res.partner'].create({
            'name': 'Test Partner',
            'phone': '+15551112222',
        })
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': partner.phone,
            'partner': partner.id,
        })
        self.assertEqual(contact.partner, partner)

    def test_done_status_completed(self):
        """Test done_status is True for 'completed' status."""
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110001',
            'status': 'completed',
        })
        self.assertTrue(contact.done_status)

    def test_done_status_busy(self):
        """Test done_status is True for 'busy' status."""
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110002',
            'status': 'busy',
        })
        self.assertTrue(contact.done_status)

    def test_done_status_no_answer(self):
        """Test done_status is True for 'no-answer' status."""
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110003',
            'status': 'no-answer',
        })
        self.assertTrue(contact.done_status)

    def test_done_status_canceled(self):
        """Test done_status is True for 'canceled' status."""
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110004',
            'status': 'canceled',
        })
        self.assertTrue(contact.done_status)

    def test_done_status_failed(self):
        """Test done_status is True for 'failed' status."""
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110005',
            'status': 'failed',
        })
        self.assertTrue(contact.done_status)

    def test_done_status_queued_is_false(self):
        """Test done_status is False for 'queued' status."""
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110006',
            'status': 'queued',
        })
        self.assertFalse(contact.done_status)

    def test_done_status_in_progress_is_false(self):
        """Test done_status is False for 'in-progress' status."""
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110007',
            'status': 'in-progress',
        })
        self.assertFalse(contact.done_status)

    def test_done_status_not_validated_is_false(self):
        """Test done_status is False for 'not-validated' status."""
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110008',
            'status': 'not-validated',
        })
        self.assertFalse(contact.done_status)

    def test_retry_logic_within_attempts(self):
        """Test that a contact with remaining attempts is returned by get_next_contact."""
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110009',
            'dial_attempts': 3,
            'current_attempt': 1,
            'status': 'no-answer',
        })
        next_contact = self.callout.get_next_contact()
        self.assertEqual(next_contact, contact)

    def test_retry_logic_exhausted_attempts(self):
        """Test that a contact with exhausted attempts is not returned."""
        self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110010',
            'dial_attempts': 2,
            'current_attempt': 2,
            'status': 'no-answer',
        })
        next_contact = self.callout.get_next_contact()
        self.assertFalse(next_contact)

    def test_validate_answer_flag(self):
        """Test that validate_answer can be set and read correctly."""
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110011',
            'validate_answer': True,
        })
        self.assertTrue(contact.validate_answer)

    def test_ref_model_and_ref_res_id(self):
        """Test that reference model and ID can be stored on a contact."""
        partner = self.env['res.partner'].create({'name': 'Ref Test'})
        contact = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110012',
            'ref_model': 'res.partner',
            'ref_res_id': partner.id,
        })
        self.assertEqual(contact.ref_model, 'res.partner')
        self.assertEqual(contact.ref_res_id, partner.id)

    def test_contact_ordering(self):
        """Test that contacts are ordered by id (ascending)."""
        c1 = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110020',
        })
        c2 = self.env['connect.callout_contact'].create({
            'callout': self.callout.id,
            'phone_number': '+15551110021',
        })
        contacts = self.env['connect.callout_contact'].search([
            ('callout', '=', self.callout.id),
        ])
        self.assertEqual(contacts[0], c1)
        self.assertEqual(contacts[-1], c2)

    def test_cascade_delete_on_callout(self):
        """Test that deleting the callout cascades to contacts."""
        callout = self.env['connect.callout'].create({'name': 'Cascade Test'})
        contact = self.env['connect.callout_contact'].create({
            'callout': callout.id,
            'phone_number': '+15551110030',
        })
        contact_id = contact.id
        callout.unlink()
        remaining = self.env['connect.callout_contact'].search([('id', '=', contact_id)])
        self.assertFalse(remaining)
