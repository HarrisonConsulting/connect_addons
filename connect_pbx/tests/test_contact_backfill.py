# -*- coding: utf-8 -*-
"""The contact backfill fills what a text and its conversation lack, once."""

import importlib.util
import os

from odoo.modules import get_module_path
from odoo.tests import TransactionCase, tagged


def _backfill():
    path = os.path.join(get_module_path('connect_pbx'), 'migrations',
                        '19.0.1.0.16', 'post-migration.py')
    spec = importlib.util.spec_from_file_location('contact_backfill_migration', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged('post_install', '-at_install')
class TestContactBackfill(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Partner = cls.env['res.partner']
        cls.ann = Partner.create({'name': 'Ann Backfill'})
        cls.bob = Partner.create({'name': 'Bob Backfill'})
        cls.line = '+15550006000'
        # Settle what the database already holds so each count below is ours.
        _backfill().backfill_contacts(cls.env.cr)

    def _conversation(self, other):
        return self.env['connect.conversation'].get_or_create(
            'sms', self.line, other)

    def _message(self, conversation, **vals):
        return self.env['connect.message'].create(dict({
            'status': 'sent',
            'from_number': conversation.phone_a,
            'to_number': conversation.phone_b,
            'body': 'hello',
            'conversation_id': conversation.id,
        }, **vals))

    def _run(self):
        self.env.flush_all()
        counts = _backfill().backfill_contacts(self.env.cr)
        self.env.invalidate_all()
        return counts

    def test_text_sent_from_a_contact_takes_that_contact(self):
        sent = self._message(
            self._conversation('+15550006001'),
            res_model='res.partner', res_id=self.ann.id)
        self.assertEqual(self._run()[0], 1)
        self.assertEqual(sent.partner, self.ann)

    def test_text_whose_source_is_gone_or_not_a_contact_is_left(self):
        gone = self.env['res.partner'].create({'name': 'Gone Backfill'})
        gone_id = gone.id
        gone.unlink()
        missing = self._message(
            self._conversation('+15550006002'),
            res_model='res.partner', res_id=gone_id)
        other = self._message(
            self._conversation('+15550006003'),
            res_model='res.users', res_id=self.env.uid)
        self.assertEqual(self._run()[0], 0)
        self.assertFalse(missing.partner | other.partner)

    def test_text_with_a_contact_keeps_it(self):
        kept = self._message(
            self._conversation('+15550006004'),
            res_model='res.partner', res_id=self.ann.id, partner=self.bob.id)
        self._run()
        self.assertEqual(kept.partner, self.bob)

    def test_conversation_takes_the_one_contact_of_its_texts(self):
        conversation = self._conversation('+15550006005')
        self._message(conversation, partner=self.ann.id)
        self._message(conversation)
        self.assertEqual(self._run()[1], 1)
        self.assertEqual(conversation.partner_id, self.ann)
        self.assertEqual(conversation.name, 'Ann Backfill')

    def test_conversation_with_two_contacts_names_neither(self):
        conversation = self._conversation('+15550006006')
        self._message(conversation, partner=self.ann.id)
        self._message(conversation, partner=self.bob.id)
        self.assertEqual(self._run()[1], 0)
        self.assertFalse(conversation.partner_id)

    def test_conversation_with_a_contact_keeps_it(self):
        conversation = self.env['connect.conversation'].get_or_create(
            'sms', self.line, '+15550006007', partner=self.bob)
        self._message(conversation, partner=self.ann.id)
        self._run()
        self.assertEqual(conversation.partner_id, self.bob)

    def test_second_run_changes_nothing(self):
        conversation = self._conversation('+15550006008')
        self._message(conversation, res_model='res.partner', res_id=self.ann.id)
        self.assertEqual(self._run(), (1, 1))
        self.assertEqual(self._run(), (0, 0))
