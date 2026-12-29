"""Texts and delivery receipts through the signed public webhooks."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from uuid import uuid4

from twilio.request_validator import RequestValidator

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, new_test_user, tagged

from .common import fixture_number

TOKEN = 'fixture-token'
PNG = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89'
       b'\x00\x00\x00\rIDATx\xdac\xfc\xcf\xc0P\x0f\x00\x04\x85\x01\x80\x84\xa9\x8c!\x00\x00\x00\x00IEND\xaeB`\x82')
LINE = fixture_number(70)
CUSTOMER = fixture_number(71)
STRANGER = fixture_number(72)


def key(prefix):
    return prefix + uuid4().hex


@tagged('post_install', '-at_install')
class MessageWebhookCase(HttpCase):
    """One line, one customer and the signed webhooks that carry their texts."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.account = key('AC')
        cls.settings = cls.env['connect.settings'].sudo()
        for field, value in {
            'account_sid': cls.account, 'auth_token': TOKEN, 'twilio_signature_mode': 'token',
            'twilio_verify_requests': True, 'twilio_auto_sync': False, 'twilio_region': 'us1',
            'number_search_operation': '=', 'recording_storage': 'odoo_filestore',
            'delete_provider_media': False,
        }.items():
            cls.settings.set_param(field, value)
        cls.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', False)
        cls.env['connect.twilio.number'].create({'phone_number': LINE})
        cls.company = cls.env.ref('connect.user_connect_webhook').company_id
        cls.partner = cls.env['res.partner'].create({'name': 'Webhook Customer', 'phone': CUSTOMER})
        cls.reader = new_test_user(
            cls.env, login='webhook-reader', password='webhook-reader', company_id=cls.company.id,
            groups='base.group_user,base.group_partner_manager,connect.group_user')
        cls.messages = cls.env['connect.message'].sudo()

    def _post(self, path, data, signature=None):
        url = self.base_url() + path
        signature = signature or RequestValidator(TOKEN).compute_signature(
            url.replace('http:', 'https:'), data)
        return self.url_open(url, data=data, headers={'X-Twilio-Signature': signature})

    def _text(self, body='Hello', media=(), sid=None, prefix='', sender=CUSTOMER, **extra):
        """One text from the customer, as Twilio posts it. Returns the stored message."""
        sid = sid or key('MM' if media else 'SM')
        data = {
            'AccountSid': self.account, 'MessageSid': sid, 'SmsSid': sid, 'SmsMessageSid': sid,
            'SmsStatus': 'received', 'From': prefix + sender, 'To': prefix + LINE, 'Body': body,
            'NumMedia': str(len(media)), 'NumSegments': '1', 'ApiVersion': '2010-04-01', **extra}
        for index, media_sid in enumerate(media):
            data['MediaContentType%d' % index] = 'image/png'
            data['MediaUrl%d' % index] = 'https://api.twilio.com/2010-04-01/Accounts/%s/Messages/%s/Media/%s' % (
                self.account, sid, media_sid)
        answer = self._post('/twilio/webhook/message', data)
        self.assertEqual(answer.status_code, 200)
        self.assertIn('<Response', answer.text)
        return self.messages.search([('message_sid', '=', sid)])

    def _posts(self, message):
        return self.env['mail.message'].sudo().search([('connect_message', '=', message.id)])

    def _sent(self, record, **values):
        return self.messages.create({
            'message_sid': key('SM'), 'account_sid': self.account, 'message_type': 'sms', 'status': 'sent',
            'from_number': LINE, 'to_number': CUSTOMER, 'body': 'From us', 'sender_user': self.reader.id,
            'res_model': record._name, 'res_id': record.id, 'partner': self.partner.id, **values})

    def _other_company(self):
        return (self.env['res.company'].search([('id', '!=', self.company.id)], limit=1)
                or self.env['res.company'].create({'name': 'Second office'}))

    def _held(self):
        """A text from a number that contacts of two companies hold."""
        self.env['res.partner'].create([
            {'name': 'Holder %s' % company.id, 'phone': STRANGER, 'company_id': company.id}
            for company in (self.company, self._other_company())])
        message = self._text('Private words', sender=STRANGER, media=[key('ME')])
        self.assertTrue(message.twilio_unmatched)
        return message

    def _user(self, login, group):
        return new_test_user(self.env, login=login, company_id=self.company.id,
                             groups='base.group_user,base.group_partner_manager,' + group)

    def _fails(self, model, method):
        return patch.object(type(self.env[model]), method, side_effect=ValueError('fixture'))

    def _sent_at(self, after, stop=timedelta()):
        """Twilio's answer to when each text was sent, counted from now. A stored text is the STOP."""
        now = datetime.now(timezone.utc)

        def text(sid):
            stored = self.messages.sudo().search_count([('message_sid', '=', sid), ('body', '=ilike', 'stop')])
            message = MagicMock()
            message.fetch.return_value.date_created = now + (stop if stored else after)
            return message
        client = MagicMock()
        client.messages.side_effect = text
        return patch.object(type(self.env['connect.settings']), 'get_client', return_value=client)


@tagged('post_install', '-at_install')
class TestMessageWebhook(MessageWebhookCase):

    def test_a_text_reaches_its_contact_and_the_chatter(self):
        message = self._text('Hello <b>there</b>')
        self.assertEqual(len(message), 1)
        self.assertEqual((message.direction, message.message_type, message.status), ('incoming', 'sms', 'received'))
        self.assertEqual(message.partner, self.partner)
        self.assertEqual((message.res_model, message.res_id), ('res.partner', self.partner.id))
        self.assertTrue(message.with_user(self.reader).has_access('read'))
        post = self._posts(message)
        self.assertEqual((post.model, post.res_id), ('res.partner', self.partner.id))
        self.assertEqual(post.author_id, self.partner)
        self.assertIn('Hello &lt;b&gt;there', post.body)

    def test_whatsapp_text_reaches_its_contact(self):
        message = self._text(prefix='whatsapp:')
        self.assertEqual((message.message_type, message.from_number, message.to_number), ('WhatsApp', CUSTOMER, LINE))
        self.assertEqual(message.partner, self.partner)
        self.assertEqual(len(self._posts(message)), 1)

    def test_rcs_text_is_stored(self):
        message = self._text(prefix='rcs:')
        self.assertEqual((message.message_type, message.from_number), ('RCS', CUSTOMER))

    def test_pictures_are_archived_and_readable(self):
        files = [key('ME'), key('ME')]
        message = self._text('', media=files)
        self.assertEqual((message.message_type, message.num_media), ('mms', 2))
        self.assertEqual(message.media_ids.sorted('sequence').mapped('media_sid'), files)
        self.assertEqual(message.media_ids.mapped('content_type'), ['image/png', 'image/png'])
        post = self._posts(message)
        self.assertEqual(post.res_id, self.partner.id)
        self.assertIn('Media in Connect', post.body)
        self.assertNotIn('twilio.com', post.body)
        self.assertNotIn('twilio.com', message.media_widget)
        answer = MagicMock(status_code=200, headers={'Content-Type': 'image/png', 'Content-Length': str(len(PNG))})
        answer.__enter__.return_value = answer
        answer.iter_content.side_effect = lambda **kw: iter([PNG])
        with patch('odoo.addons.connect.models.media_fetch.requests.get', return_value=answer) as get, \
                patch.object(type(self.env['ir.cron']), '_commit_progress', return_value=60.0):
            self.env['connect.message.media'].sudo()._cron_archive_message_media()
        self.assertEqual(
            sorted(call.args[0].rsplit('/', 1)[1] for call in get.call_args_list if self.account in call.args[0]),
            sorted(files))
        self.assertTrue(all(media._archive_available() for media in message.media_ids))
        self.authenticate('webhook-reader', 'webhook-reader')
        shown = self.url_open('/connect/message/media/%s' % message.media_ids[0].id)
        self.assertEqual((shown.status_code, shown.headers['Content-Type'], shown.content), (200, 'image/png', PNG))

    def test_a_picture_from_another_host_is_dropped_and_the_text_kept(self):
        with self.assertLogs('odoo.addons.connect.models.message_media', 'WARNING'):
            message = self._text('Look', sid=key('MM'), NumMedia='1', MediaContentType0='image/png',
                                 MediaUrl0='https://files.example.test/x')
        self.assertEqual(message.body, 'Look')
        self.assertFalse(message.media_ids)
        self.assertEqual(self._posts(message).res_id, self.partner.id)

    def test_a_new_number_becomes_a_contact(self):
        message = self._text(sender=STRANGER)
        contact = self.env['res.partner'].search([('phone', '=', STRANGER)])
        self.assertEqual(len(contact), 1)
        self.assertEqual((message.res_model, message.res_id), ('res.partner', contact.id))
        self.assertEqual((message.partner, self._posts(message).author_id), (contact, contact))
        self.assertTrue(message.with_user(self.reader).has_access('read'))
        again = self._text(sender=STRANGER)
        self.assertEqual(again.res_id, contact.id)

    def test_a_person_sharing_the_company_number_is_the_contact(self):
        office = self.env['res.partner'].create({'name': 'Shop', 'is_company': True, 'phone': STRANGER})
        person = self.env['res.partner'].create({'name': 'Owner', 'parent_id': office.id, 'phone': STRANGER})
        message = self._text(sender=STRANGER)
        self.assertEqual(message.partner, person)
        self.assertTrue(message.with_user(self.reader).has_access('read'))
        self.assertEqual(self._posts(message).res_id, person.id)

    def test_two_people_on_one_number_name_no_contact(self):
        self.env['res.partner'].create([
            {'name': 'First Person', 'phone': STRANGER}, {'name': 'Second Person', 'phone': STRANGER}])
        message = self._text(sender=STRANGER, media=[key('ME')])
        self.assertEqual(len(message), 1)
        self.assertFalse(message.partner or message.res_model or message.res_id)
        self.assertTrue(message.with_user(self.reader).has_access('read'))
        self.assertTrue(message.media_ids.with_user(self.reader).has_access('read'))

    def test_a_reply_goes_to_the_record_we_wrote_from(self):
        project = self.env['res.partner'].create({'name': 'Job site'})
        self._sent(project)
        message = self._text('Yes please')
        self.assertEqual((message.res_model, message.res_id), ('res.partner', project.id))
        self.assertEqual(message.partner, self.partner)
        self.assertEqual(self._posts(message).res_id, project.id)

    def test_a_reply_from_a_shared_number_names_the_contact_we_wrote_from(self):
        ann, _bob = self.env['res.partner'].create([
            {'name': 'Ann Household', 'phone': STRANGER}, {'name': 'Bob Household', 'phone': STRANGER}])
        self._sent(ann, to_number=STRANGER, partner=False)
        message = self._text('Yes please', sender=STRANGER)
        self.assertEqual((message.partner, message.res_model, message.res_id), (ann, 'res.partner', ann.id))
        self.assertEqual(self._posts(message).author_id, ann)

    def test_a_reply_goes_to_the_latest_record_we_wrote_from(self):
        first, latest = self.env['res.partner'].create([{'name': 'First job'}, {'name': 'Latest job'}])
        self._sent(first)
        self._sent(latest)
        message = self._text('Yes please')
        self.assertEqual((message.res_model, message.res_id), ('res.partner', latest.id))
        self.assertTrue(message.with_user(self.reader).has_access('read'))
        self.assertEqual(self._posts(message).res_id, latest.id)

    def test_a_reply_after_the_record_is_deleted_goes_to_the_contact(self):
        gone = self.env['res.partner'].create({'name': 'Gone'})
        self._sent(gone)
        gone.unlink()
        message = self._text('Yes please')
        self.assertEqual((message.partner, message.res_id), (self.partner, self.partner.id))
        self.assertTrue(message.with_user(self.reader).has_access('read'))

    def test_texts_from_two_companies_settle_no_record_and_keep_the_stop(self):
        ours, theirs = self.env['res.partner'].create([
            {'name': 'Our job', 'company_id': self.company.id},
            {'name': 'Their job', 'company_id': self._other_company().id}])
        self._sent(ours)
        self._sent(theirs)
        message = self._text('Stop', media=[key('ME')])
        self.assertTrue(message.twilio_unmatched)
        self.assertFalse(message.res_id or self._posts(message))
        self.assertFalse(message.with_user(self.reader).has_access('read'))
        self.assertFalse(message.media_ids.with_user(self.reader).has_access('read'))
        self.assertEqual(self.env['connect.twilio.messaging.consent'].sudo().search([
            ('account_sid', '=', self.account), ('recipient', '=', CUSTOMER), ('sender', '=', LINE)]).decision, 'opt-out')
        self.assertTrue(self.env['connect.contact.revocation'].sudo().search_count(
            [('external_id', '=', message.message_sid)]))

    def test_one_name_in_two_companies_names_no_contact(self):
        self.env['res.partner'].create([
            {'name': 'Same Name', 'phone': STRANGER, 'company_id': company.id}
            for company in (self.company, self._other_company())])
        message = self._text(sender=STRANGER)
        self.assertTrue(message.twilio_unmatched)
        self.assertFalse(message.partner or message.res_id)

    def test_a_contact_of_another_company_keeps_its_text(self):
        other = self._other_company()
        contact = self.env['res.partner'].create(
            {'name': 'Their customer', 'phone': STRANGER, 'company_id': other.id})
        message = self._text(sender=STRANGER)
        self.assertEqual((message.partner, message.twilio_company_id), (contact, other))
        self.assertEqual(self._posts(message).res_id, contact.id)
        self.assertFalse(message.with_user(self.reader).has_access('read'))

    def test_texts_sent_before_and_after_an_update_are_one_conversation(self):
        """A row the earlier version wrote names no company and no region."""
        self._sent(self.partner)
        self._sent(self.partner, twilio_company_id=self.company.id, twilio_message_region='us1')
        message = self._text('Yes please')
        self.assertFalse(message.twilio_unmatched)
        self.assertEqual((message.partner, message.res_id), (self.partner, self.partner.id))
        self.assertTrue(message.with_user(self.reader).has_access('read'))

    def test_a_text_without_a_record_does_not_hide_the_reply(self):
        self._sent(self.partner)
        self._sent(self.partner, res_model=False, res_id=False)
        message = self._text('Yes please')
        self.assertFalse(message.twilio_unmatched)
        self.assertEqual((message.partner, message.res_id), (self.partner, self.partner.id))
        self.assertTrue(message.with_user(self.reader).has_access('read'))

    def test_a_whatsapp_reply_finds_the_text_an_earlier_version_sent(self):
        """A row the earlier version wrote does not name the sender's registration."""
        sender = self.env['connect.whatsapp_sender'].create({'number': LINE, 'status': 'ONLINE', 'sid': key('XE')})
        quoted, latest = self.env['res.partner'].create([{'name': 'Quoted job'}, {'name': 'Latest job'}])
        old = self._sent(quoted, message_type='WhatsApp')
        self._sent(latest, message_type='WhatsApp')
        reply = self._text('This one', prefix='whatsapp:', OriginalRepliedMessageSid=old.message_sid)
        self.assertEqual((reply.parent_message, reply.res_id), (old, quoted.id))
        plain = self._text('And yes', prefix='whatsapp:')
        self.assertEqual(plain.res_id, latest.id)
        self.assertFalse((reply + plain).filtered('twilio_unmatched'))
        self.assertEqual(plain.twilio_wa_registration, sender.sid)
        elsewhere = self._sent(quoted, message_type='WhatsApp', twilio_wa_registration=key('XE'))
        kept = self._text('Still yes', prefix='whatsapp:', OriginalRepliedMessageSid=elsewhere.message_sid)
        self.assertEqual((kept.parent_message, kept.res_id), (self.messages, latest.id))

    def _revoked(self, message):
        return self.env['connect.contact.revocation'].sudo().search_count([('external_id', '=', message.message_sid)])

    def test_a_failing_step_never_takes_the_text_or_its_stop(self):
        for model, method, prefix in (
                ('connect.twilio.messaging.consent', '_inbound', ''),
                ('connect.twilio.whatsapp.permission', '_record_reply', 'whatsapp:')):
            with self.subTest(method), self._fails(model, method), \
                    self.assertLogs('odoo.addons.connect_twilio.models.message', 'WARNING') as log:
                message = self._text('Stop', prefix=prefix)
            self.assertEqual((message.body, message.res_id), ('Stop', self.partner.id))
            self.assertTrue(message.with_user(self.reader).has_access('read'))
            self.assertEqual(len(self._posts(message)), 1)
            self.assertTrue(self._revoked(message))
            self.assertNotIn(CUSTOMER, ''.join(log.output))

    def test_a_failing_match_holds_the_text_and_keeps_the_stop(self):
        with self._fails('connect.message', '_twilio_conversation'), \
                self.assertLogs('odoo.addons.connect_twilio.models.message', 'WARNING'):
            message = self._text('Stop')
        self.assertTrue(message.twilio_unmatched)
        self.assertTrue(self._revoked(message))
        self.assertEqual(self.env['connect.twilio.messaging.consent'].sudo().search([
            ('account_sid', '=', self.account), ('recipient', '=', CUSTOMER), ('sender', '=', LINE)]).decision, 'opt-out')

    def test_a_text_that_cannot_be_received_is_held_with_its_stop(self):
        admin = self._user('webhook-admin', 'connect.group_admin')
        for method, media in (('get_receive_message_values', []), ('_twilio_store_text', [key('ME')])):
            with self.subTest(method), self._fails('connect.message', method), \
                    self.assertLogs('odoo.addons.connect_twilio.models.message', 'WARNING'):
                message = self._text('Stop', media=media)
            self.assertEqual((len(message), message.body, message.from_number, message.to_number, message.direction),
                             (1, 'Stop', CUSTOMER, LINE, 'incoming'))
            self.assertEqual((message.message_type, message.num_media), ('mms' if media else 'sms', len(media)))
            self.assertTrue(message.twilio_unmatched)
            self.assertFalse(message.with_user(self.reader).has_access('read'))
            self.assertEqual((message.twilio_opt_out_type, self._revoked(message)), ('STOP', 1))
        self.assertEqual(self.env['mail.message'].search_count([
            ('partner_ids', 'in', admin.partner_id.ids), ('message_type', '=', 'user_notification')]), 1)

    def test_a_text_stays_readable_when_its_record_cannot_be_created(self):
        with self._fails('res.partner', 'create_record_from_message'), \
                self.assertLogs('odoo.addons.connect_twilio.models.message', 'WARNING'):
            message = self._text(sender=STRANGER)
        self.assertFalse(message.res_id or message.twilio_unmatched)
        self.assertTrue(message.with_user(self.reader).has_access('read'))

    def test_a_text_delivered_again_after_a_failure_is_stored_once(self):
        sid = key('SM')
        data = {'AccountSid': self.account, 'MessageSid': sid, 'SmsStatus': 'received',
                'From': CUSTOMER, 'To': LINE, 'Body': 'Stop', 'NumMedia': '0'}
        with self._fails('connect.message', 'get_receive_message_values'), \
                self._fails('connect.message', '_twilio_store_bare'), \
                self.assertLogs('odoo.addons.connect_twilio.models.message', 'WARNING'), \
                self.assertLogs('odoo.http', 'ERROR'):
            self.assertEqual(self._post('/twilio/webhook/message', data).status_code, 500)
        self.assertFalse(self.messages.search([('message_sid', '=', sid)]))
        message = self._text('Stop', sid=sid)
        self.assertEqual((len(message), message.res_id, len(self._posts(message))), (1, self.partner.id, 1))
        self.assertEqual(self._revoked(message), 1)

    def test_a_recovered_stop_is_recorded_unless_a_later_text_undid_it(self):
        consent = self.env['connect.twilio.messaging.consent'].sudo()
        webhook = self.env['connect.message'].with_user(self.env.ref('connect.user_connect_webhook'))

        def recover(sender, received, body='Stop'):
            sid = key('SM')
            webhook._receive_twilio({'AccountSid': self.account, 'MessageSid': sid, 'SmsStatus': 'received',
                                     'From': sender, 'To': LINE, 'Body': body}, recovered_at=received)
            decision = consent.search([('account_sid', '=', self.account), ('recipient', '=', sender),
                                       ('sender', '=', LINE)]).decision
            return self.messages.search([('message_sid', '=', sid)]), decision

        hour_ago = fields.Datetime.now() - timedelta(hours=1)
        message, decision = recover(CUSTOMER, hour_ago)
        self.assertEqual((message.twilio_opt_out_type, decision), ('STOP', 'opt-out'))
        self._text('START', OptOutType='START')
        self.assertEqual(recover(CUSTOMER, hour_ago)[1], 'opt-in')
        self.assertFalse(recover(STRANGER, hour_ago, body='START')[1])

    def test_administrators_are_told_once_that_a_text_is_held(self):
        admin = self._user('webhook-admin', 'connect.group_admin')
        notices = [('partner_ids', 'in', admin.partner_id.ids), ('message_type', '=', 'user_notification')]
        self._text()
        self.assertFalse(self.env['mail.message'].search(notices))
        message = self._held()
        self._text('More private words', sender=STRANGER)
        notice = self.env['mail.message'].search(notices)
        self.assertEqual(len(notice), 1)
        self.assertIn('id=%s&' % message.id, notice.body.replace('&amp;', '&'))
        self.assertNotIn(self.reader.partner_id, notice.partner_ids)
        self.assertNotIn('Private words', notice.body)
        self.assertNotIn(STRANGER, notice.body)

    def test_a_company_without_a_connect_administrator_tells_its_system_administrators(self):
        system = self._user('webhook-system', 'base.group_system')
        group = self.env.ref('connect.group_admin')
        self.assertNotIn(system, group.all_user_ids)
        self.env.cr.execute('UPDATE res_users SET active = false WHERE id IN %s', [tuple(group.all_user_ids.ids or [0])])
        self.env.invalidate_all()
        self._held()
        notice = self.env['mail.message'].search([
            ('partner_ids', 'in', system.partner_id.ids), ('message_type', '=', 'user_notification')])
        self.assertEqual(len(notice), 1)
        self.assertIn(self.company.name, notice.body)

    def test_each_company_is_told_of_its_own_held_text(self):
        admin = self._user('webhook-admin', 'connect.group_admin')
        first = self._held()
        first.twilio_company_id = self._other_company()
        self._text('More private words', sender=STRANGER)
        self.assertEqual(self.env['mail.message'].search_count([
            ('partner_ids', 'in', admin.partner_id.ids), ('message_type', '=', 'user_notification')]), 2)

    def test_an_administrator_files_a_held_text(self):
        admin = self._user('webhook-admin', 'connect.group_admin')
        message = self._held()
        self.assertIn(message, self.messages.with_user(admin).search([('twilio_unmatched', '=', True)]))
        contact = self.env['res.partner'].search([('phone', '=', STRANGER), ('company_id', '=', self.company.id)])
        action = message.with_user(admin).action_twilio_file()
        filing = self.env[action['res_model']].with_user(admin).with_context(action['context'])
        filing.create({'record': 'res.partner,%s' % contact.id}).action_file()
        self.assertEqual((message.partner, message.res_model, message.res_id, message.twilio_company_id),
                         (contact, 'res.partner', contact.id, self.company))
        self.assertTrue(message.with_user(self.reader).has_access('read'))
        self.assertTrue(message.media_ids.with_user(self.reader).has_access('read'))
        self.assertEqual(self._posts(message).res_id, contact.id)
        with self.assertRaises(UserError):
            filing.create({'record': 'res.partner,%s' % self.partner.id}).action_file()

    def test_only_an_administrator_files_a_text(self):
        message = self._held()
        with self.assertRaises(AccessError):
            message.with_user(self.reader)._twilio_file(self.partner)
        with self.assertRaises(AccessError):
            self.env['connect.twilio.message.filing'].with_user(self.reader).create(
                {'message_id': message.id, 'record': 'res.partner,%s' % self.partner.id})
        self.assertTrue(message.twilio_unmatched)

    def test_a_replayed_webhook_changes_nothing(self):
        sid, media = key('MM'), [key('ME')]
        first = self._text(media=media, sid=sid)
        again = self._text(media=media, sid=sid)
        self.assertEqual(first, again)
        self.assertEqual((len(first), len(first.media_ids), len(self._posts(first))), (1, 1, 1))

    def test_stop_help_and_start(self):
        consent = self.env['connect.twilio.messaging.consent'].sudo()
        domain = [('account_sid', '=', self.account), ('recipient', '=', CUSTOMER), ('sender', '=', LINE)]
        asked = self._text('HELP', OptOutType='HELP')
        self.assertEqual(asked.twilio_opt_out_type, 'HELP')
        self.assertFalse(consent.search(domain))
        stopped = self._text('Stop')
        self.assertEqual(stopped.twilio_opt_out_type, 'STOP')
        self.assertEqual(len(self._posts(stopped)), 1)
        self.assertEqual(consent.search(domain).decision, 'opt-out')
        row = self.env['connect.contact.revocation'].sudo().search([('external_id', '=', stopped.message_sid)])
        self.assertEqual((row.source, row.kind, row.keyword, row.line_e164), ('twilio', 'keyword', 'stop', LINE))
        with self._sent_at(timedelta(seconds=2)):
            self._text('START', OptOutType='START')
        self.assertEqual(consent.search(domain).decision, 'opt-in')

    def test_a_start_sent_after_a_stop_that_arrived_late_stands(self):
        consent = self.env['connect.twilio.messaging.consent'].sudo()
        domain = [('account_sid', '=', self.account), ('recipient', '=', CUSTOMER), ('sender', '=', LINE)]
        self._text('Stop')
        with self._sent_at(timedelta(seconds=-20), stop=timedelta(seconds=-60)):
            self._text('START', OptOutType='START')
        self.assertEqual(consent.search(domain).decision, 'opt-in')

    def test_a_start_that_arrives_after_a_newer_stop_does_not_undo_it(self):
        consent = self.env['connect.twilio.messaging.consent'].sudo()
        domain = [('account_sid', '=', self.account), ('recipient', '=', CUSTOMER), ('sender', '=', LINE)]
        self._text('Stop')
        with self._sent_at(timedelta(seconds=-20)):
            late = self._text('START', OptOutType='START')
        self.assertEqual((late.body, late.res_id), ('START', self.partner.id))
        self.assertEqual(consent.search(domain).decision, 'opt-out')
        self.assertFalse(self._revoked(late))
        with patch.object(type(self.env['connect.settings']), 'get_client', side_effect=ValueError('fixture')), \
                self.assertLogs('odoo.addons.connect_twilio.models.message', 'WARNING'):
            self._text('START', OptOutType='START')
        self.assertEqual(consent.search(domain).decision, 'opt-out')

    def test_delivery_receipts_reach_the_sent_text(self):
        def receipt(message, status, **extra):
            return self._post('/twilio/webhook/message_status', {
                'AccountSid': self.account, 'MessageSid': message.message_sid, 'SmsSid': message.message_sid,
                'MessageStatus': status, 'SmsStatus': status, 'From': LINE, 'To': CUSTOMER, **extra})
        message = self._sent(self.partner, status='queued')
        for status in ('sent', 'delivered', 'delivered', 'sent'):
            self.assertEqual(receipt(message, status).status_code, 200)
        self.assertEqual((message.status, message.has_error), ('delivered', False))
        refused = self._sent(self.partner, status='queued')
        receipt(refused, 'undelivered', ErrorCode='30003')
        self.assertEqual((refused.status, refused.error_code, refused.has_error), ('undelivered', '30003', True))

    def test_an_unsigned_text_is_refused(self):
        sid = key('SM')
        answer = self._post('/twilio/webhook/message', {
            'AccountSid': self.account, 'MessageSid': sid, 'SmsStatus': 'received',
            'From': CUSTOMER, 'To': LINE, 'Body': 'Hello'}, signature='forged')
        self.assertEqual(answer.status_code, 403)
        self.assertFalse(self.messages.search([('message_sid', '=', sid)]))
