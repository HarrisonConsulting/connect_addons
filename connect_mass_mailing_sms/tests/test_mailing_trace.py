# -*- coding: utf-8 -*-
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestMailingTraceContactRefused(TransactionCase):

    def test_trace_takes_contact_refused(self):
        """A refused mailing text is reported as refused on its trace."""
        mailing = self.env['mailing.mailing'].create({
            'name': 'Contact gate', 'subject': 'Contact gate', 'mailing_type': 'sms',
            'body_plaintext': 'Hello',
        })
        trace = self.env['mailing.trace'].create({
            'trace_type': 'sms', 'mass_mailing_id': mailing.id,
            'model': 'res.partner', 'res_id': self.env.user.partner_id.id,
        })
        trace.write({'trace_status': 'error', 'failure_type': 'sms_contact_refused'})
        self.assertEqual(trace.failure_type, 'sms_contact_refused')
        self.assertFalse(self.env['connect.contact.gate']._trace_lacks_refused())
