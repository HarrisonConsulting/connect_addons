# -*- coding: utf-8 -*-
"""A conversation previews media-only messages and names its last failure."""

import importlib.util

from odoo import Command, modules
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestConversationPreviews(TransactionCase):

    def _message(self, **vals):
        base = {'from_number': '+13125550190', 'to_number': '+13125550101', 'status': 'received'}
        return self.env['connect.message'].sudo().create({**base, **vals})

    def test_media_only_message_previews_its_kind(self):
        message = self._message(body='', media_ids=[
            Command.create({'content_type': 'image/png', 'media_url': 'x'})])
        if not message.conversation_id:
            self.skipTest('no provider module files messages into conversations')
        self.assertEqual(message.conversation_id.last_message_body, 'Photo')

    def test_failure_reason_reaches_the_conversation(self):
        message = self._message(body='hi', status='failed', has_error=True,
                                error_message='Number unreachable')
        if not message.conversation_id:
            self.skipTest('no provider module files messages into conversations')
        conversation = message.conversation_id
        self.assertTrue(conversation.has_error)
        self.assertEqual(conversation.last_error_message, 'Number unreachable')
        message.write({'has_error': False, 'error_message': False})
        self.assertFalse(conversation.last_error_message)

    def test_chat_thread_carries_the_failure_reason(self):
        message = self._message(body='hi', status='failed', has_error=True,
                                error_message='Number unreachable')
        if not message.conversation_id:
            self.skipTest('no provider module files messages into conversations')
        rows = message.conversation_id.get_messages()
        self.assertEqual(rows[-1]['error_message'], 'Number unreachable')

    def test_migration_refreshes_a_blank_media_only_preview(self):
        conversation = self.env['connect.conversation'].create({
            'channel_type': 'sms', 'phone_a': '+13125550101', 'phone_b': '+13125550190'})
        self._message(body='', conversation_id=conversation.id, media_ids=[
            Command.create({'content_type': 'image/png', 'media_url': 'x'})])
        conversation.last_message_preview = False
        path = modules.module.get_module_path('connect_pbx') + \
            '/migrations/19.0.1.0.15/post-migration.py'
        spec = importlib.util.spec_from_file_location('connect_pbx_post_1_0_15', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        migration.migrate(self.env.cr, '19.0.1.0.14')
        self.assertEqual(conversation.last_message_body, 'Photo')
        migration.migrate(self.env.cr, '19.0.1.0.14')
        self.assertEqual(conversation.last_message_body, 'Photo')
