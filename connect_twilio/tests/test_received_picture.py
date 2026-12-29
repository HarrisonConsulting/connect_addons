"""A picture a customer texts, from the signed request to the person who opens it."""
from unittest.mock import patch
from uuid import uuid4

from twilio.request_validator import RequestValidator

from odoo.addons.connect.models import media_fetch
from odoo.addons.connect.system_parameters import set_system_param
from odoo.tests import HttpCase, new_test_user, tagged

from .common import fixture_number

PNG = b'\x89PNG\r\n\x1a\n' + b'picture' * 8
CUSTOMER = fixture_number(91)
LINE = fixture_number(92)


class Reply:
    """What the carrier's file host answers."""

    status_code = 200

    def __init__(self):
        self.headers = {'Content-Type': 'image/png', 'Content-Length': str(len(PNG))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_content(self, chunk_size):
        yield PNG


@tagged('post_install', '-at_install')
class TestReceivedPicture(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.account, cls.token = 'AC' + uuid4().hex, uuid4().hex
        cls.settings = cls.env['connect.settings'].sudo()
        for name, value in (('twilio_signature_mode', 'token'), ('twilio_auto_sync', False), ('twilio_region', 'us1'),
                            ('account_sid', cls.account), ('auth_token', cls.token), ('twilio_verify_requests', True),
                            ('recording_storage', 'odoo_filestore'), ('delete_provider_media', False)):
            cls.settings.set_param(name, value)
        set_system_param(cls.env, 'connect.api_url', 'https://messages.example.org/')
        cls.settings.invalidate_model(['api_url'])
        # A neutralized copy of a database queues no file.
        cls.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', False)
        cls.reader = cls._login('picture-reader', 'base.group_user,connect.group_user')
        cls.other = cls._login('picture-other', 'base.group_user,connect.group_user')
        cls._login('picture-admin', 'base.group_user,connect.group_admin')
        cls._login('picture-employee', 'base.group_user')
        cls._login('picture-portal', 'base.group_portal')

    @classmethod
    def _login(cls, login, groups):
        return new_test_user(cls.env, login=login, password=login, groups=groups)

    def setUp(self):
        super().setUp()
        self.fetched = []
        self.startPatcher(patch.object(media_fetch.requests, 'get', side_effect=self._carrier))
        self.startPatcher(patch.object(
            type(self.env['ir.cron']), '_commit_progress', autospec=True, return_value=60.0))

    def _carrier(self, url, auth=None, **kwargs):
        self.fetched.append((url, auth))
        return Reply()

    def _text(self, host='api.twilio.com', signed=True, change=None):
        """Post a text with one picture. Returns the answer and the stored text."""
        sid = 'MM' + uuid4().hex
        self.picture_url = 'https://%s/2010-04-01/Accounts/%s/Messages/%s/Media/ME%s' % (
            host, self.account, sid, uuid4().hex)
        form = {'AccountSid': self.account, 'MessageSid': sid, 'SmsStatus': 'received', 'Body': 'see this',
                'From': CUSTOMER, 'To': LINE, 'NumMedia': '1',
                'MediaUrl0': self.picture_url, 'MediaContentType0': 'image/png'}
        url = self.base_url() + '/twilio/webhook/message'
        signature = RequestValidator(self.token).compute_signature(url.replace('http:', 'https:'), form)
        answer = self.url_open(url, data=dict(form, **(change or {})),
                               headers={'X-Twilio-Signature': signature} if signed else {})
        return answer, self.env['connect.message'].search([('message_sid', '=', sid)])

    def _archive(self):
        self.env['connect.message.media']._cron_archive_message_media()

    def _open(self, login, *paths):
        self.authenticate(login, login)
        return [self.url_open(path, allow_redirects=False) for path in paths]

    def test_a_signed_picture_is_kept(self):
        answer, message = self._text()
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(len(message.media_ids), 1)
        self.assertFalse(self.fetched, 'The callback does not wait for the file.')
        self._archive()
        self.assertEqual(self.fetched, [(self.picture_url, (self.account, self.token))])
        self.assertEqual(message.media_ids._read_archive_copy(), (PNG, 'image/png'))

    def test_a_picture_on_another_host_is_never_fetched(self):
        for host in ('files.example.org', 'api.twilio.com.example.org', 'api.twilio.com@files.example.org'):
            with self.subTest(host=host):
                answer, message = self._text(host=host)
                self.assertEqual(answer.status_code, 200)
                self.assertEqual(len(message), 1, 'The words are kept.')
                self.assertFalse(message.media_ids)
        self._archive()
        self.assertFalse(self.fetched)

    def test_a_request_that_fails_verification_keeps_nothing(self):
        before = self.env['connect.message.media'].search_count([])
        for label, options in (('unsigned', {'signed': False}), ('changed', {'change': {'Body': 'other'}}),
                               ('other file', {'change': {'MediaUrl0': 'https://api.twilio.com/other'}})):
            with self.subTest(label):
                answer, message = self._text(**options)
                self.assertEqual(answer.status_code, 403)
                self.assertFalse(message)
        self.settings.set_param('twilio_verify_requests', False)
        answer, message = self._text()
        self.assertEqual(answer.status_code, 403)
        self.assertFalse(message)
        self.assertEqual(self.env['connect.message.media'].search_count([]), before)
        self.assertFalse(self.fetched)

    def test_who_cannot_read_the_text_cannot_open_its_picture(self):
        _answer, message = self._text()
        self._archive()
        media = message.media_ids
        attachment = self.env['ir.attachment'].search([
            ('res_model', '=', media._name), ('res_id', '=', media.id), ('res_field', '=', 'content')])
        self.assertEqual(len(attachment), 1)
        picture = '/connect/message/media/%d' % media.id
        paths = (picture, '/web/content/connect.message.media/%d/content' % media.id,
                 '/web/image/connect.message.media/%d/content' % media.id, '/web/content/%d' % attachment.id)
        message.write({'sender_user': self.reader.id, 'twilio_unmatched': False, 'twilio_company_id': False})
        self.assertEqual(self._open('picture-reader', picture)[0].content, PNG)

        elsewhere = self.env['res.company'].create({'name': 'Another office'})
        for label, values, login in (
                ('text of a colleague', {}, 'picture-other'),
                ('held text', {'twilio_unmatched': True}, 'picture-reader'),
                ('text of another company', {'twilio_company_id': elsewhere.id}, 'picture-reader'),
                ('no Connect access', {'sender_user': False}, 'picture-employee'),
                ('portal', {'sender_user': False}, 'picture-portal')):
            message.write(dict({'sender_user': self.reader.id, 'twilio_unmatched': False,
                                'twilio_company_id': False}, **values))
            self.env.flush_all()
            readable = self.env['connect.message'].with_user(
                self.env['res.users'].search([('login', '=', login)])).browse(message.id).has_access('read')
            self.assertFalse(readable, label)
            for path, answer in zip(paths, self._open(login, *paths)):
                with self.subTest(label, path=path.replace(str(media.id), 'N')):
                    self.assertNotIn(b'picturepicture', answer.content)
        message.write({'sender_user': self.reader.id, 'twilio_unmatched': True, 'twilio_company_id': False})
        self.assertEqual(self._open('picture-admin', picture)[0].content, PNG)
        self.logout()
        for path in paths:
            self.assertNotIn(b'picturepicture', self.url_open(path, allow_redirects=False).content)
