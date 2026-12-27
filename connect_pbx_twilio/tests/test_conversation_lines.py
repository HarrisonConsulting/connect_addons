# -*- coding: utf-8 -*-
"""Every line on every installed provider lands in a conversation, and a
contact's Messages opens that contact's conversations.

The inbound cases go through each provider's own receive path, as its webhook
would; nothing is sent to a carrier.
"""

import importlib.util
import os
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.modules.module import get_module_path
from odoo.tests import TransactionCase, tagged

THEM = '+13125550190'
TWILIO_LINE = '+13125550101'
VOICETEL_LINE = '+13125550102'
TEXTABLE_LINE = '+13125550103'


def _installed(env, module):
    return bool(env['ir.module.module'].sudo().search_count(
        [('name', '=', module), ('state', '=', 'installed')]))


@tagged('post_install', '-at_install')
class TestConversationLines(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Message = cls.env['connect.message']
        cls.Conversation = cls.env['connect.conversation']
        cls.webhook_user = cls.env.ref('connect.user_connect_webhook')
        cls.contact = cls.env['res.partner'].create({'name': 'Lines Contact', 'phone': THEM})
        cls.company = cls.env['res.partner'].create({'name': 'Lines Company', 'is_company': True})
        cls.contact.parent_id = cls.company
        cls.account_sid = 'AC' + '1' * 32
        settings = cls.env['connect.settings'].sudo()
        settings.set_param('account_sid', cls.account_sid)
        if 'connect.twilio.number' in cls.env:
            cls.env['connect.twilio.number'].sudo().create({'phone_number': TWILIO_LINE})
        if 'connect.voicetel.number' in cls.env:
            settings.set_param('voicetel_account_sid', cls.account_sid)
            settings.set_param('voicetel_auto_sync', False)
            cls.env['connect.voicetel.number'].sudo().create({'phone_number': VOICETEL_LINE})
        if 'connect.textable.number' in cls.env:
            cls.textable_number = cls.env['connect.textable.number'].sudo().create({
                'name': 'Lines Textable',
                'phone_number': TEXTABLE_LINE,
                'textable_user_id': 'lines-textable-user',
            })

    def test_new_sms_uses_composer_without_contact(self):
        wizard = self.env['connect.conversation_wizard'].create({
            'channel_type': 'sms', 'phone': '+13125550199',
        })
        with patch.object(type(self.env['sms.composer']), '_default_outgoing_callerid',
                          return_value=TWILIO_LINE) as default, patch.object(
                type(self.env['connect.settings']), '_get_message_provider', return_value='twilio'):
            self.assertEqual(wizard.phone_a, TWILIO_LINE)
            wizard.channel_type = 'whatsapp'
            with patch.object(type(self.env['connect.whatsapp_sender']), 'get_default_sender',
                              return_value=False):
                self.assertFalse(wizard.phone_a)
            wizard.channel_type = 'sms'
            self.assertEqual(wizard.phone_a, TWILIO_LINE)
            default.return_value = False
            with self.assertRaisesRegex(ValidationError, 'No outgoing number configured'):
                wizard.action_start_conversation()
            default.return_value = TWILIO_LINE
            action = wizard.action_start_conversation()
            conv = self.Conversation.browse(action['res_id'])
            self.assertFalse(conv.partner_id)
            self.assertEqual((conv.phone_a, conv.phone_b), (TWILIO_LINE, wizard.phone))
            self.assertEqual(conv.provider, 'twilio')
            self.assertEqual(wizard.action_start_conversation()['res_id'], conv.id)

    def _params(self, sid, line, body='hello'):
        return {
            'AccountSid': self.account_sid, 'SmsStatus': 'received', 'MessageSid': sid,
            'From': THEM, 'To': line, 'Body': body, 'NumMedia': '0',
        }

    def _assert_on_line(self, message, line, provider):
        self.assertTrue(message, 'the inbound message was recorded')
        conversation = message.conversation_id
        self.assertTrue(conversation, 'the message is in a conversation')
        self.assertEqual(conversation.phone_a, line)
        self.assertEqual(conversation.phone_b, THEM)
        self.assertEqual(conversation.provider, provider)
        self.assertEqual(conversation.partner_id, self.contact)
        return conversation

    # ------------------------------------------------------------------
    # Every provider's lines
    # ------------------------------------------------------------------

    def test_own_lines_name_each_provider(self):
        lines = self.Message._own_lines()
        expected = {
            'connect.twilio.number': (TWILIO_LINE, 'twilio'),
            'connect.voicetel.number': (VOICETEL_LINE, 'voicetel'),
            'connect.textable.number': (TEXTABLE_LINE, 'textable'),
        }
        for model, (line, provider) in expected.items():
            if model in self.env:
                with self.subTest(provider=provider):
                    self.assertEqual(lines.get(line), provider)
        self.assertTrue(set(lines) <= self.Message._own_numbers())

    def test_twilio_inbound_lands_in_a_conversation(self):
        if not _installed(self.env, 'connect_twilio'):
            self.skipTest('connect_twilio is not installed')
        self.Message.with_user(self.webhook_user).receive(self._params('SMlinestwilio01', TWILIO_LINE))
        message = self.Message.sudo().search([('message_sid', '=', 'SMlinestwilio01')])
        self._assert_on_line(message, TWILIO_LINE, 'twilio')

    def test_voicetel_inbound_lands_in_a_conversation(self):
        if not _installed(self.env, 'connect_voicetel'):
            self.skipTest('connect_voicetel is not installed')
        self.Message.with_user(self.webhook_user).voicetel_receive(
            self._params('SMlinesvoicetel1', VOICETEL_LINE))
        message = self.Message.sudo().search([('message_sid', '=', 'SMlinesvoicetel1')])
        self._assert_on_line(message, VOICETEL_LINE, 'voicetel')

    def test_textable_inbound_lands_in_a_conversation(self):
        if not _installed(self.env, 'connect_textable'):
            self.skipTest('connect_textable is not installed')
        message = self.Message.sudo()._receive_textable(
            self.textable_number, 'lines-textable-uid-1', THEM, TEXTABLE_LINE, 'hello')
        self._assert_on_line(message, TEXTABLE_LINE, 'textable')

    def test_reply_joins_the_inbound_conversation(self):
        if not _installed(self.env, 'connect_twilio'):
            self.skipTest('connect_twilio is not installed')
        inbound = self.Message.sudo().create({
            'from_number': THEM, 'to_number': TWILIO_LINE, 'body': 'in', 'status': 'received'})
        outbound = self.Message.sudo().create({
            'from_number': TWILIO_LINE, 'to_number': THEM, 'body': 'out', 'status': 'sent',
            'sender_user': self.env.user.id})
        self.assertEqual(inbound.conversation_id, outbound.conversation_id)
        self.assertEqual(inbound.conversation_id.message_count, 2)

    def test_each_line_is_its_own_conversation(self):
        lines = [line for line, provider in self.Message._own_lines().items()
                 if line in (TWILIO_LINE, VOICETEL_LINE, TEXTABLE_LINE)]
        if len(lines) < 2:
            self.skipTest('fewer than two providers are installed')
        messages = self.Message.sudo().create([
            {'from_number': THEM, 'to_number': line, 'body': line, 'status': 'received',
             'partner': self.contact.id}
            for line in lines])
        conversations = messages.mapped('conversation_id')
        self.assertEqual(len(conversations), len(lines))
        self.assertEqual(set(conversations.mapped('phone_a')), set(lines))

    def test_unknown_line_is_threaded_by_direction(self):
        """A number no provider owns still threads: the direction decides."""
        inbound = self.Message.sudo().create({
            'from_number': THEM, 'to_number': '+13125550177', 'body': 'x', 'status': 'received'})
        self.assertEqual(inbound.conversation_id.phone_a, '+13125550177')
        self.assertFalse(inbound.conversation_id.provider)

    def test_archived_conversation_comes_back_on_a_new_message(self):
        first = self.Message.sudo().create({
            'from_number': THEM, 'to_number': '+13125550178', 'body': 'a', 'status': 'received'})
        conversation = first.conversation_id
        conversation.active = False
        second = self.Message.sudo().create({
            'from_number': THEM, 'to_number': '+13125550178', 'body': 'b', 'status': 'received'})
        self.assertEqual(second.conversation_id, conversation)
        self.assertTrue(conversation.active)

    # ------------------------------------------------------------------
    # Backfill of messages recorded while nothing threaded them
    # ------------------------------------------------------------------

    def _migration(self):
        path = os.path.join(
            get_module_path('connect_pbx'),
            'migrations', '19.0.1.0.10', 'end-migrate.py')
        spec = importlib.util.spec_from_file_location('connect_pbx_end_migrate_10', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_backfill_threads_and_puts_the_line_first(self):
        if not _installed(self.env, 'connect_twilio'):
            self.skipTest('connect_twilio is not installed')
        message = self.Message.sudo().create({
            'from_number': THEM, 'to_number': TWILIO_LINE, 'body': 'old', 'status': 'received'})
        conversation = message.conversation_id
        # As the database holds them: an unthreaded message and a
        # conversation with the line second and no provider.
        message.conversation_id = False
        conversation.write({'phone_a': THEM, 'phone_b': TWILIO_LINE, 'provider': False})
        self._migration().migrate(self.env.cr, '19.0.1.0.9')
        self.env.invalidate_all()
        self.assertEqual(message.conversation_id, conversation)
        self.assertEqual(conversation.phone_a, TWILIO_LINE)
        self.assertEqual(conversation.phone_b, THEM)
        self.assertEqual(conversation.provider, 'twilio')

    # ------------------------------------------------------------------
    # The contact's Messages button and the search view
    # ------------------------------------------------------------------

    def test_contact_messages_opens_its_conversations(self):
        mine = self.Message.sudo().create({
            'from_number': THEM, 'to_number': '+13125550179', 'body': 'mine',
            'status': 'received', 'partner': self.contact.id})
        other = self.Message.sudo().create({
            'from_number': '+13125550191', 'to_number': '+13125550179', 'body': 'not mine',
            'status': 'received'})
        for partner in (self.contact, self.company):
            with self.subTest(partner=partner.name):
                action = partner.action_connect_conversations()
                self.assertEqual(action['res_model'], 'connect.conversation')
                self.assertTrue(action['view_mode'].startswith('kanban'))
                found = self.Conversation.search(action['domain'])
                self.assertIn(mine.conversation_id, found)
                self.assertNotIn(other.conversation_id, found)

    def test_contact_form_button_opens_the_conversations(self):
        from lxml import etree
        view = self.env.ref('base.view_partner_form')
        arch = etree.tostring(view._get_combined_arch(), encoding='unicode')
        self.assertIn('name="action_connect_conversations"', arch)
        self.assertNotIn('action_connect_message_partner', arch)

    def test_search_filters_and_groups_by_line_and_provider(self):
        arch = self.Conversation.get_views([(False, 'search')])['views']['search']['arch']
        for needle in ('name="group_line"', 'name="group_provider"',
                       'name="phone_a"', 'name="provider"'):
            with self.subTest(needle=needle):
                self.assertIn(needle, arch)
