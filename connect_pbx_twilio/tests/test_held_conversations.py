"""A held text stays out of conversations until an administrator files it."""

import importlib.util
import os
from unittest.mock import patch
from uuid import uuid4

from odoo.modules.module import get_module_path
from odoo.tests import tagged

from odoo.addons.connect_twilio.tests.test_message_webhook import (
    CUSTOMER, LINE, STRANGER, MessageWebhookCase, key,
)


@tagged('post_install', '-at_install')
class TestHeldConversations(MessageWebhookCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.conversations = cls.env['connect.conversation']

    def _with(self, number):
        return self.conversations.search([('phone_a', '=', LINE), ('phone_b', '=', number)])

    def _migrate(self):
        path = os.path.join(get_module_path('connect_pbx'), 'migrations', '19.0.2.1.4', 'end-migrate.py')
        spec = importlib.util.spec_from_file_location('connect_pbx_end_2_1_4', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, '19.0.2.1.3')
        self.env.invalidate_all()

    def test_a_held_text_joins_its_conversation_once_filed(self):
        message = self._held()
        self.assertFalse(message.conversation_id)
        self.assertFalse(self._with(STRANGER))
        contact = self.env['res.partner'].search([('phone', '=', STRANGER), ('company_id', '=', self.company.id)])
        message.with_user(self._user('held-admin', 'connect.group_admin'))._twilio_file(contact)
        conversation = self._with(STRANGER)
        self.assertEqual(message.conversation_id, conversation)
        self.assertEqual((conversation.partner_id, conversation.company_id), (contact, self.company))
        self.assertEqual(conversation.with_user(self.reader).last_message_body, 'Private words')

    def test_a_conversation_is_read_by_its_company(self):
        message = self._text('Company words')
        conversation = message.conversation_id
        self.assertEqual(conversation.company_id, self.company)
        self.assertTrue(conversation.with_user(self.reader).has_access('read'))
        message.twilio_company_id = self._other_company()
        self.assertEqual(conversation.company_id, self._other_company())
        self.assertFalse(conversation.with_user(self.reader).has_access('read'))

    def test_a_shared_conversation_shows_no_words_of_another_company(self):
        shared = self._text('Company words')
        conversation = shared.conversation_id
        self._text('Other words').twilio_company_id = self._other_company()
        self.env.invalidate_all()
        seen = conversation.with_user(self.reader)
        self.assertFalse(conversation.company_id)
        self.assertTrue(seen.has_access('read'))
        self.assertFalse(seen.last_message_body)
        self.assertNotIn(seen, seen.search([('last_message_body', 'ilike', 'Other words')]))
        self.assertEqual(seen.message_ids, shared)
        admin = conversation.with_user(self._user('shared-admin', 'connect.group_admin'))
        self.assertEqual(admin.last_message_body, 'Other words')

    def test_a_conversation_without_a_company_stays_visible(self):
        conversation = self.conversations.create({'channel_type': 'sms', 'phone_a': LINE, 'phone_b': CUSTOMER})
        self.messages.create({'from_number': CUSTOMER, 'to_number': LINE, 'body': 'Old', 'status': 'received',
                              'conversation_id': conversation.id})
        self._migrate()
        self.assertFalse(conversation.company_id)
        self.assertEqual(conversation.with_user(self.reader).last_message_body, 'Old')

    def test_the_update_takes_held_texts_out_of_conversations(self):
        """As an earlier version left them: one made by a held text, one it joined, one a person opened."""
        held = self._held()
        guess = self.env['res.partner'].search([('phone', '=', STRANGER)], limit=1)
        made = self.conversations.create(
            {'channel_type': 'sms', 'phone_a': LINE, 'phone_b': STRANGER, 'partner_id': guess.id})
        kept = self._text('Company words')
        joined = kept.conversation_id
        joined.partner_id = guess
        opened = self.conversations.create({'channel_type': 'sms', 'phone_a': LINE, 'phone_b': '+12025550188'})
        self.env.cr.execute("UPDATE connect_conversation SET create_date = create_date - interval '1 hour' "
                            "WHERE id = %s", [opened.id])
        texts = held | self.messages.create([{
            'message_sid': key('SM'), 'account_sid': self.account, 'from_number': STRANGER, 'to_number': LINE,
            'body': 'Private words', 'status': 'received', 'twilio_unmatched': True,
            'twilio_company_id': self.company.id} for _index in range(2)])
        self.env.flush_all()
        for text, conversation in zip(texts, (made, joined, opened)):
            self.env.cr.execute('UPDATE connect_message SET conversation_id = %s, partner = %s WHERE id = %s',
                                [conversation.id, guess.id, text.id])
        # A conversation made for a text is created with it, in one transaction.
        self.env.cr.execute('UPDATE connect_message SET create_date = (SELECT create_date FROM connect_conversation '
                            'WHERE id = %s) WHERE id = %s', [made.id, held.id])
        self.env.invalidate_all()
        for _run in range(2):
            self._migrate()
            self.assertFalse(texts.conversation_id or texts.partner)
            self.assertFalse(made.exists())
            self.assertEqual((joined.message_ids, joined.partner_id.id, joined.company_id),
                             (kept, False, self.company))
            self.assertEqual(joined.last_message_body, 'Company words')
            self.assertTrue(opened.exists())
            self.assertFalse(opened.last_message_body)

    def test_the_update_files_voicemails_left_unfiled(self):
        call = self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'no-answer', 'caller': CUSTOMER, 'called': LINE,
            'voicemail_url': 'https://api.twilio.com/2010-04-01/Accounts/%s/Recordings/%s' % (
                self.account, 'RE' + uuid4().hex)})
        with patch.object(type(call), '_send_voicemail_email') as email:
            self._migrate()
        email.assert_not_called()
        self.assertEqual(call.status, 'voicemail')
        self.assertTrue(call.voicemail_stage_id and call.voicemail_sid)
        self.assertEqual(call._file_voicemail_backlog('2026-12-27 00:00:00'), 0)

    def test_a_reply_stays_in_the_conversation_we_wrote_from(self):
        conversation = self.conversations.create(
            {'channel_type': 'sms', 'phone_a': LINE, 'phone_b': CUSTOMER[2:], 'partner_id': self.partner.id})
        self._sent(self.partner, conversation_id=conversation.id)
        self.assertEqual(self._text('A reply').conversation_id, conversation)
