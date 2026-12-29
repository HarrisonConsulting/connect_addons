# -*- coding: utf-8 -*-
"""The Send SMS dialog offers one From line, and only a line that can send."""
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestSmsComposerFrom(TransactionCase):

    def test_from_line_is_drawn_once(self):
        arch = self.env['sms.composer'].get_view(view_type='form')['arch']
        count = arch.count('name="outgoing_callerid"') + arch.count("name='outgoing_callerid'")
        self.assertEqual(count, 1)

    def test_a_line_the_provider_cannot_send_is_replaced(self):
        Composer = type(self.env['sms.composer'])
        allowed = [('+15745550138', '+15745550138')]
        with patch.object(Composer, '_list_all_numbers', return_value=allowed), \
                patch.object(Composer, '_default_outgoing_callerid', return_value='+15745550138'):
            values = self.env['sms.composer'].with_context(
                default_outgoing_callerid='+15745550149',
            ).default_get(['outgoing_callerid'])
        self.assertEqual(values['outgoing_callerid'], '+15745550138')

    def test_send_drops_a_stored_line_the_provider_cannot_use(self):
        Composer = type(self.env['sms.composer'])
        with patch.object(Composer, '_list_all_numbers', return_value=[('+15745550149', '+15745550149')]):
            composer = self.env['sms.composer'].create({
                'body': 'Did you get this message?',
                'composition_mode': 'numbers',
                'outgoing_callerid': '+15745550149',
            })
        with patch.object(Composer, '_list_all_numbers', return_value=[('+15745550138', '+15745550138')]), \
                patch.object(Composer, '_default_outgoing_callerid', return_value='+15745550138'):
            self.assertEqual(composer._outgoing_callerid_to_send(), '+15745550138')

    def test_send_passes_the_line_the_provider_can_use(self):
        Composer = type(self.env['sms.composer'])
        seen = {}

        def send(model, recipient, body, res_id, res_model, outgoing_callerid):
            seen['outgoing'] = outgoing_callerid

        # No provider of its own, so the send reaches connect whichever carriers are installed.
        with patch.object(Composer, '_list_all_numbers', return_value=[('+15745550138', '+15745550138')]), \
                patch.object(type(self.env['connect.settings']), '_get_message_provider', return_value=False):
            composer = self.env['sms.composer'].create({
                'body': 'Did you get this message?',
                'composition_mode': 'numbers',
                'numbers': '+12705550163',
                'outgoing_callerid': '+15745550138',
            })
            with patch.object(type(self.env['connect.message']), 'send', send):
                composer._action_send_sms()
        self.assertEqual(seen['outgoing'], '+15745550138')

    def test_a_typed_number_is_read_in_its_contacts_country(self):
        Composer = type(self.env['sms.composer'])
        self.env.company.country_id = self.env.ref('base.us')
        line = '+15745550138'
        contact = self.env['res.partner'].create({
            'name': 'Composer Contact', 'phone': '+442079460018', 'country_id': self.env.ref('base.uk').id})
        with patch.object(Composer, '_list_all_numbers', return_value=[(line, line)]), \
                patch.object(type(self.env['connect.settings']), '_get_message_provider', return_value=False), \
                patch.object(type(self.env['connect.message']), 'send') as send:
            composer = self.env['sms.composer'].create({
                'body': 'Hi', 'composition_mode': 'comment', 'res_model': 'res.partner', 'res_id': contact.id,
                'number_field_name': 'phone', 'outgoing_callerid': line})
            composer.recipient_single_number_itf = '020 7946 0019'
            composer._action_send_sms()
            self.assertEqual(send.call_args.args[0], '+442079460019')
            composer.write({'composition_mode': 'numbers', 'numbers': '020 7946 0020'})
            composer._action_send_sms()
            self.assertEqual(send.call_args.args[0], '+442079460020')
            send.reset_mock()
            for typed in ('not a number', '+442079460020,+442079460021', False):
                composer.numbers = typed
                with self.subTest(typed=typed), self.assertRaises(ValidationError):
                    composer._action_send_sms()
            send.assert_not_called()
