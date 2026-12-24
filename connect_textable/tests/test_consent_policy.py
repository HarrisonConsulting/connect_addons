"""Text message consent and the SMS policy: who may change them, how a
STOP and a START move consent, the HELP and STOP replies, and the
migration of the 10DLC use case. No request leaves the process."""
import importlib.util
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from psycopg2 import IntegrityError

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from ..models.consent import CATEGORY_KINDS
from ..models.message import TextableGateError
from .common import (
    CONTACT, CONTACT_2, CONTACT_3, SENDER_A, SENDER_B, FakeTextable, TextableSendCase)


@tagged('post_install', '-at_install')
class TestConsentPolicy(TextableSendCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Consent = cls.env['connect.contact.consent']
        cls.Policy = cls.env['connect.sms.policy']
        cls.connect_admin = new_test_user(
            cls.env, login='sms-consent-admin-%s' % cls.run_tag,
            groups='base.group_user,connect.group_admin')
        cls.system_admin = new_test_user(
            cls.env, login='sms-policy-system-%s' % cls.run_tag,
            groups='base.group_user,base.group_system,connect.group_admin')

    def _vals(self, number, category='marketing', phone=CONTACT, **extra):
        return dict({
            'channel_scope': 'sms', 'phone_e164': phone, 'textable_number_id': number.id,
            'kind': CATEGORY_KINDS[category], 'source': 'contract',
            'evidence_ref': 'Signed up on the booking page.',
            'wording': 'Yes, text me offers.'}, **extra)

    def _grant(self, number, category='marketing', phone=CONTACT, **extra):
        return self.Consent.create(self._vals(number, category, phone, **extra))

    def _inbound(self, body, phone=CONTACT, number=None):
        """An inbound relay message to ``number`` (A by default)."""
        number = number or self.number_a
        with self.enter_registry_test_mode():
            message = self.env['connect.message']._receive_textable(
                number, 'msg-%s' % uuid4().hex, phone, number.phone_number, body)
        self.env.invalidate_all()
        return message

    def _optouts(self, phone=CONTACT):
        return self.env['connect.textable.optout'].sudo().search([('phone', '=', phone)])

    def _blacklisted(self, phone):
        return bool(self.env['phone.blacklist'].sudo().search_count([('number', '=', phone)]))

    # ------------------------------------------------------------------
    # Text consent on the contact consent record
    # ------------------------------------------------------------------

    def test_a_consent_keeps_its_phone_in_e164(self):
        consent = self._grant(self.number_a, phone='(202) 555-0147')
        self.assertEqual(consent.phone_e164, CONTACT)
        self.assertEqual(consent.company_id, self.number_a.company_id)
        self.assertEqual(consent.state, 'granted')
        with self.assertRaises(ValidationError):
            self._grant(self.number_a, phone='not a phone')

    def test_one_standing_grant_per_phone_number_and_category(self):
        self._grant(self.number_a)
        self._grant(self.number_a, category='transactional')
        self._grant(self.number_b)
        with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError):
            self._grant(self.number_a)
            self.env.flush_all()

    def test_a_revoked_consent_stays_revoked(self):
        consent = self._grant(self.number_a)
        consent.action_revoke()
        self.assertEqual(consent.state, 'revoked')
        with self.assertRaises(UserError):
            consent.write({'revoked_at': False})
        again = self._grant(self.number_a)
        self.assertEqual(again.state, 'granted', 'A new grant after a revocation is a new row')

    def test_a_marketing_consent_needs_its_source_and_evidence(self):
        for extra in ({'source': 'manual'}, {'evidence_ref': '  '}):
            with self.subTest(extra=extra), self.assertRaises(ValidationError), self.cr.savepoint():
                self._grant(self.number_a, **extra)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self._grant(self.number_a, granted_at=fields.Datetime.now() + timedelta(days=1))
        transactional = self._grant(
            self.number_a, category='transactional', source='manual', evidence_ref=False)
        self.assertEqual(transactional.state, 'granted')

    def test_only_a_connect_admin_records_and_nobody_rewrites(self):
        with self.assertRaises(AccessError):
            self.Consent.with_user(self.sender_user).create(self._vals(self.number_a))
        consent = self.Consent.with_user(self.connect_admin).create(self._vals(self.number_a))
        for vals in ({'kind': 'informational'}, {'phone_e164': CONTACT_2},
                     {'granted_at': '2020-01-01 00:00:00'}, {'evidence_ref': 'Rewritten'}):
            with self.subTest(vals=vals), self.assertRaises(UserError):
                consent.write(vals)
        consent.action_revoke()
        self.assertTrue(consent.revoked_at)
        with self.assertRaises(UserError):
            consent.unlink()

    def test_a_connect_admin_cannot_pre_fill_a_revocation(self):
        earlier = self._grant(self.number_a, phone=CONTACT_2)
        consent = self.Consent.with_user(self.connect_admin).create(
            self._vals(self.number_a, regranted_from_id=earlier.id))
        self.assertFalse(consent.regranted_from_id)
        with self.assertRaises(AccessError):
            consent.write({'optout_id': False})

    def test_a_number_with_consents_cannot_be_deleted(self):
        self._grant(self.number_a)
        with self.assertRaises(IntegrityError), mute_logger('odoo.sql_db'), self.cr.savepoint():
            self.number_a.sudo().unlink()

    # ------------------------------------------------------------------
    # STOP and START
    # ------------------------------------------------------------------

    def test_stop_revokes_every_category_on_that_number_and_links_the_optout(self):
        marketing = self._grant(self.number_a)
        transactional = self._grant(self.number_a, category='transactional')
        elsewhere = self._grant(self.number_b)
        message = self._inbound('STOP')
        optout = self._optouts()
        self.assertEqual(optout.action, 'stop')
        self.assertTrue(self._blacklisted(CONTACT))
        self.assertRecordValues(marketing | transactional, [
            {'state': 'revoked', 'revoking_message_id': message.id, 'optout_id': optout.id},
            {'state': 'revoked', 'revoking_message_id': message.id, 'optout_id': optout.id},
        ])
        self.assertEqual(elsewhere.state, 'granted', 'A STOP to A revoked consent given to B')

    def test_start_grants_again_only_the_categories_stop_revoked(self):
        marketing = self._grant(self.number_a)
        self._inbound('STOP')
        start = self._inbound('START')
        self.assertFalse(self._blacklisted(CONTACT))
        self.assertTrue(self._optouts().filtered(lambda o: o.action == 'stop').lifted)
        standing = self.Consent.search([('phone_e164', '=', CONTACT), ('revoked_at', '=', False)])
        self.assertEqual(len(standing), 1, 'START granted a category never given')
        self.assertRecordValues(standing, [{
            'kind': 'marketing', 'textable_number_id': self.number_a.id, 'source': 'sms_reply',
            'regranted_from_id': marketing.id}])
        self.assertIn(str(start.id), standing.evidence_ref)
        self.assertEqual(marketing.state, 'revoked', 'The revoked row stays revoked on the ledger')

    def test_start_without_a_prior_consent_grants_nothing(self):
        self._inbound('STOP')
        self._inbound('START')
        self.assertFalse(self.Consent.search([('phone_e164', '=', CONTACT)]))

    def test_a_stop_past_the_cap_still_revokes_consent(self):
        self.number_a.optout_hourly_cap = 1
        self._inbound('STOP', phone=CONTACT_2)
        consent = self._grant(self.number_a)
        self._inbound('STOP')
        optout = self._optouts()
        self.assertFalse(optout.capped)
        self.assertTrue(self._blacklisted(CONTACT), 'The cap held back a STOP')
        self.assertEqual(consent.state, 'revoked', 'A STOP over the cap left the consent standing')
        self.assertEqual(consent.optout_id, optout)

    # ------------------------------------------------------------------
    # The policy
    # ------------------------------------------------------------------

    def test_only_system_administrators_edit_policy(self):
        vals = {'company_id': self.env.company.id, 'send_from': 9.0, 'send_until': 20.0}
        with self.assertRaises(AccessError):
            self.Policy.with_user(self.connect_admin).create(vals)
        policy = self.Policy.with_user(self.system_admin).create(vals)
        self.assertEqual(policy.with_user(self.connect_admin).send_from, 9.0)
        with self.assertRaises(AccessError):
            policy.with_user(self.connect_admin).write({'send_until': 23.0})
        with self.assertRaises(AccessError):
            self.number_a.with_user(self.connect_admin).write({'campaign_use_case': 'mixed'})

    def test_a_policy_is_one_per_company_and_one_per_number(self):
        self.Policy.create({'company_id': self.env.company.id})
        number_policy = self.Policy.create({'number_id': self.number_a.id})
        self.assertEqual(number_policy.company_id, self.number_a.company_id)
        for vals in ({'company_id': self.env.company.id}, {'number_id': self.number_a.id}):
            with self.subTest(vals=vals), mute_logger('odoo.sql_db'), \
                    self.assertRaises(IntegrityError), self.env.cr.savepoint():
                self.Policy.create(vals)
                self.env.flush_all()

    def test_the_send_window_must_open_before_it_closes(self):
        for start, until in ((21.0, 8.0), (8.0, 8.0), (-1.0, 8.0), (8.0, 25.0)):
            with self.subTest(start=start, until=until), mute_logger('odoo.sql_db'), \
                    self.assertRaises(IntegrityError), self.env.cr.savepoint():
                self.Policy.create({'company_id': self.env.company.id,
                                    'send_from': start, 'send_until': until})
                self.env.flush_all()

    # ------------------------------------------------------------------
    # HELP and STOP replies
    # ------------------------------------------------------------------

    def _replies_on(self, number=None):
        return self.Policy.create({
            'number_id': (number or self.number_a).id, 'keyword_replies': True,
            'help_reply': 'Alpha: appointment texts. Reply STOP to opt out.',
            'stop_confirmation': 'Alpha: you will receive no more messages.'})

    def _reply(self, message, kind, fake):
        with self.enter_registry_test_mode(), fake.installed():
            sent = self.Policy._send_keyword_reply(
                self.number_a.id, message.from_number, message.id, kind)
        return sent.sudo()

    def test_keyword_replies_are_off_by_default(self):
        self.Policy.create({'number_id': self.number_a.id, 'help_reply': 'Help text'})
        message = self._inbound('HELP')
        fake = FakeTextable()
        self.assertFalse(self._reply(message, 'help', fake))
        self.assertEqual(fake.calls, [])
        self.assertFalse(self._intents())

    def test_help_gets_the_help_reply_from_the_same_number(self):
        policy = self._replies_on()
        message = self._inbound('Help?')
        fake = FakeTextable(200)
        sent = self._reply(message, 'help', fake)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(json.loads(fake.calls[0].request.body), {
            'to': CONTACT, 'from': SENDER_A, 'message': policy.help_reply})
        self.assertEqual(sent.textable_state, 'sent_unconfirmed')
        self.assertFalse(self._optouts(), 'HELP changed the opt-outs')

    def test_a_marketing_only_number_still_answers_help(self):
        self.number_a.campaign_use_case = 'marketing'
        policy = self._replies_on()
        message = self._inbound('HELP')
        fake = FakeTextable(200)
        sent = self._reply(message, 'help', fake)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(sent.textable_state, 'sent_unconfirmed')
        self.assertEqual(json.loads(fake.calls[0].request.body)['message'], policy.help_reply)

    def _confirm(self, message, body, key=None, fake=None):
        """Send ``body`` as a reply to ``message`` through the gate, as the
        number's own user, under the keyword-reply key unless ``key`` is
        given; return the intent codes it recorded."""
        key = key or 'keyword-reply:%s' % message.id
        actor = self.Policy._number_actor(self.number_a)
        before = self._intents()
        try:
            with self.enter_registry_test_mode(), fake.installed():
                self.env['connect.message'].with_user(actor).with_context(
                    connect_sms_keyword_reply=message.id)._textable_send(
                    message.from_number, body, sender_number=self.number_a,
                    idempotency_key=key)
        except TextableGateError as error:
            self.env.invalidate_all()
            return error.textable_code
        self.env.invalidate_all()
        return (self._intents() - before).mapped('state')

    def test_the_stop_confirmation_reaches_the_opted_out_phone_once(self):
        policy = self._replies_on()
        message = self._inbound('STOP')
        self.assertTrue(self._blacklisted(CONTACT))
        fake = FakeTextable(200)
        sent = self._reply(message, 'stop', fake)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(json.loads(fake.calls[0].request.body), {
            'to': CONTACT, 'from': SENDER_A, 'message': policy.stop_confirmation})
        self.assertEqual(sent.textable_state, 'sent_unconfirmed')

    def test_a_real_inbound_stop_queues_one_confirmation_after_commit(self):
        policy = self._replies_on()
        hooks = []
        with patch.object(type(self.env.cr.postcommit), 'add', lambda _self, fn: hooks.append(fn)):
            message = self._inbound('STOP')
        hooks = [hook for hook in hooks if hook.__name__ == 'reply']
        self.assertEqual(len(hooks), 1)
        self.assertTrue(self._optouts().filtered(lambda o: o.message_id == message).ids)
        fake = FakeTextable(200)
        with self.enter_registry_test_mode(), fake.installed():
            hooks[0]()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(json.loads(fake.calls[0].request.body)['message'], policy.stop_confirmation)
        self.env.invalidate_all()
        optout = self._optouts().filtered(lambda o: o.message_id == message)
        self.assertTrue(optout.confirmation_claimed)

    def test_a_real_inbound_stop_with_keyword_replies_off_sends_nothing(self):
        self.Policy.create({'number_id': self.number_a.id, 'stop_confirmation': 'Alpha: bye.'})
        hooks = []
        with patch.object(type(self.env.cr.postcommit), 'add', lambda _self, fn: hooks.append(fn)):
            self._inbound('STOP')
        fake = FakeTextable(200)
        with self.enter_registry_test_mode(), fake.installed():
            for hook in hooks:
                if hook.__name__ == 'reply':
                    hook()
        self.assertEqual(fake.calls, [])

    def test_a_forged_stop_message_does_not_unlock_the_opted_out_phone(self):
        policy = self._replies_on()
        self._inbound('STOP')
        forged = self.env['connect.message'].with_user(self.sender_user).create({
            'message_type': 'sms', 'from_number': CONTACT, 'to_number': SENDER_A,
            'body': 'STOP', 'status': 'received', 'textable_state': 'received',
            'textable_number_id': self.number_a.id, 'textable_keyword': 'STOP'})
        fake = FakeTextable(200)
        self.assertEqual(
            self._confirm(forged, policy.stop_confirmation, fake=fake),
            'recipient_opted_out')
        self.assertEqual(fake.calls, [])

    def test_a_composer_send_with_the_context_and_the_exact_text_is_refused(self):
        policy = self._replies_on()
        message = self._inbound('STOP')
        fake = FakeTextable(200)
        self.assertEqual(
            self._confirm(message, policy.stop_confirmation, 'composer-%s' % uuid4().hex, fake),
            'keyword_reply_unverified')
        self.assertEqual(fake.calls, [])
        with self.enter_registry_test_mode(), fake.installed():
            with self.assertRaises(TextableGateError):
                self.env['connect.message'].with_user(self.sender_user).with_context(
                    connect_sms_keyword_reply=message.id).send(
                    CONTACT, policy.stop_confirmation)
        self.assertEqual(fake.calls, [])

    def test_a_public_send_under_the_keyword_reply_key_is_refused(self):
        policy = self._replies_on()
        message = self._inbound('STOP')
        fake = FakeTextable(200)
        with self.enter_registry_test_mode(), fake.installed():
            with self.assertRaises(TextableGateError) as refused:
                self.env['connect.message'].with_user(self.sender_user).with_context(
                    connect_sms_keyword_reply=message.id).send(
                    CONTACT, policy.stop_confirmation,
                    idempotency_key='keyword-reply:%s' % message.id)
        self.assertEqual(refused.exception.textable_code, 'recipient_opted_out')
        self.assertEqual(fake.calls, [])
        self.env.invalidate_all()
        sent = self._reply(message, 'stop', fake)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(sent.textable_state, 'sent_unconfirmed')

    def test_a_retry_with_the_keyword_context_is_refused(self):
        policy = self._replies_on()
        failed = self._send(CONTACT_2, policy.stop_confirmation, FakeTextable(400))
        self.assertEqual(failed.textable_state, 'failed')
        stop = self._inbound('STOP', phone=CONTACT_2)
        fake = FakeTextable(200)
        with self.enter_registry_test_mode(), fake.installed():
            with self.assertRaises(TextableGateError):
                failed.with_user(self.sender_user).with_context(
                    connect_sms_keyword_reply=stop.id).action_textable_retry()
        self.assertEqual(fake.calls, [])

    def test_a_second_confirmation_of_the_same_stop_is_refused(self):
        policy = self._replies_on()
        message = self._inbound('STOP')
        first = FakeTextable(200)
        self._reply(message, 'stop', first)
        self.assertEqual(len(first.calls), 1)
        second = FakeTextable(200)
        self.assertEqual(
            self._confirm(message, policy.stop_confirmation, 'keyword-reply:%s' % message.id,
                          second),
            [])
        self.assertEqual(second.calls, [])
        self.assertEqual(
            self._confirm(message, policy.stop_confirmation, 'again-%s' % uuid4().hex, second),
            'keyword_reply_unverified')
        self.assertEqual(second.calls, [])

    def test_a_confirmation_after_five_minutes_is_refused(self):
        policy = self._replies_on()
        message = self._inbound('STOP')
        self.env.cr.execute(
            'UPDATE connect_message SET create_date = %s WHERE id = %s',
            (fields.Datetime.now() - timedelta(minutes=6), message.id))
        self.env.invalidate_all()
        fake = FakeTextable(200)
        self.assertEqual(
            self._confirm(message, policy.stop_confirmation, fake=fake),
            'recipient_opted_out')
        self.assertEqual(fake.calls, [])

    def test_help_to_an_opted_out_phone_is_refused(self):
        self._replies_on()
        stop = self._inbound('STOP')
        help_message = self._inbound('HELP')
        self.assertTrue(self._blacklisted(CONTACT))
        fake = FakeTextable(200)
        self.assertFalse(self._reply(help_message, 'help', fake))
        self.assertEqual(fake.calls, [])
        self.assertEqual(stop.textable_keyword, 'STOP')
        self.assertIn('recipient_opted_out', self._intents().mapped('refusal_code'))

    def test_a_body_other_than_the_confirmation_is_refused(self):
        policy = self._replies_on()
        message = self._inbound('STOP')
        fake = FakeTextable(200)
        self.assertEqual(
            self._confirm(message, policy.stop_confirmation + ' Join our offers!',
                          'extra-%s' % uuid4().hex, fake),
            'keyword_reply_unverified')
        self.assertEqual(fake.calls, [])

    def test_a_reply_to_a_keyword_sent_to_another_number_is_refused(self):
        self._replies_on()
        message = self._inbound('STOP', number=self.number_b)
        fake = FakeTextable()
        self.assertFalse(self._reply(message, 'stop', fake))
        self.assertEqual(fake.calls, [])
        self.env.invalidate_all()
        self.assertEqual(self._intents().mapped('refusal_code'), ['keyword_reply_unverified'])
        self.assertEqual(message.from_number, CONTACT)
        self.assertEqual(message.to_number, SENDER_B)

    # ------------------------------------------------------------------
    # Migration of the 10DLC use case
    # ------------------------------------------------------------------

    def test_the_use_case_migration_maps_unknown_values_to_unset(self):
        numbers = self.number_a | self.number_b | self._number(
            'Charlie line', '+12015550125', 'tx-user-charlie', 'acct-c', 'key-c-SECRET')
        numbers |= self._number('Delta line', '+12015550126', 'tx-user-delta', 'acct-d', 'key-d')
        numbers |= self._number('Echo line', '+12015550129', 'tx-user-echo', 'acct-e', 'key-e')
        self.env.flush_all()
        legacy = ('Account notifications', ' Marketing ', 'Low Volume Mixed',
                  'Seasonal promos', 'mixed')
        for number, value in zip(numbers, legacy):
            self.env.cr.execute(
                'UPDATE connect_textable_number SET campaign_use_case = %s WHERE id = %s',
                (value, number.id))
        path = Path(__file__).parents[1] / 'migrations/19.0.1.4.0/post-migrate.py'
        spec = importlib.util.spec_from_file_location('use_case_migration', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        expected = ['transactional', 'marketing', 'mixed', 'unset', 'mixed']
        for _run in range(2):
            migration.migrate(self.env.cr, '19.0.1.3.0')
            self.env.invalidate_all()
            self.assertEqual(numbers.mapped('campaign_use_case'), expected)

    # ------------------------------------------------------------------
    # Migration of STOPs held back by the cap
    # ------------------------------------------------------------------

    def test_migration_blacklists_capped_stops(self):
        Optout = self.env['connect.textable.optout'].sudo()
        company = self.number_a.company_id

        def row(number, phone, action, **extra):
            return Optout.create(dict({
                'phone': phone, 'number_id': number.id, 'company_id': company.id,
                'action': action, 'keyword': action.upper()}, **extra))

        held = row(self.number_a, CONTACT, 'stop', capped=True)
        consent = self._grant(self.number_a)
        restarted = row(self.number_a, CONTACT_2, 'stop', capped=True)
        row(self.number_a, CONTACT_2, 'start', capped=True)
        elsewhere = row(self.number_b, CONTACT_3, 'stop', capped=True)
        row(self.number_a, CONTACT_3, 'start')
        path = Path(__file__).parents[1] / 'migrations/19.0.1.4.0/post-migrate.py'
        spec = importlib.util.spec_from_file_location('capped_stop_migration', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        for _run in range(2):
            migration.migrate(self.env.cr, '19.0.1.3.0')
            self.env.invalidate_all()
            self.assertTrue(self._blacklisted(CONTACT), 'A capped STOP stayed off the blacklist')
            self.assertTrue(held.created_entry)
            self.assertFalse(held.capped)
            self.assertTrue(consent.revoked_at, 'The consent of a capped STOP stood')
            self.assertEqual(consent.optout_id, held)
            self.assertFalse(self._blacklisted(CONTACT_2),
                             'A STOP followed by a START was blacklisted')
            self.assertTrue(restarted.capped)
            self.assertTrue(self._blacklisted(CONTACT_3),
                            'A START to another number lifted a STOP it never answered')
            self.assertTrue(elsewhere.created_entry)
