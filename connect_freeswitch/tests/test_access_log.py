"""The shared webhook token never reaches the HTTP access log."""
import logging
import secrets
import threading
from unittest.mock import patch
from uuid import uuid4

from odoo.tests import HttpCase, tagged
from odoo.tools.misc import dumpstacks

from ..controllers.access_log import hide_token


@tagged('post_install', '-at_install')
class TestAccessLog(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.token = secrets.token_urlsafe(32)
        cls.env['connect.settings'].sudo().set_param('freeswitch_webhook_token', cls.token)

    def _request(self, method, path):
        """Send a real request. Returns its status and what the HTTP server logged."""
        with self.assertLogs('werkzeug', logging.INFO) as captured:
            answer = self.opener.request(method, self.base_url() + path, data=b'', allow_redirects=False)
        return answer.status_code, '\n'.join(captured.output)

    def test_a_running_server_logs_no_token(self):
        upload = '%s.wav' % uuid4()
        parking = '/freeswitch/webhook/parking?event=other&slot=1&token=%s&uuid=1'
        for method, path, accepted in (
                ('PUT', '/freeswitch/webhook/recording/%s/' + upload, True),
                ('POST', '/freeswitch/webhook/voicemail/%s/' + upload, True),
                ('PUT', '//freeswitch/webhook/recording/%s/' + upload, False),
                ('PUT', '/freeswitch%%2Fwebhook%%2Frecording%%2F%s%%2F' + upload, False),
                ('GET', '/freeswitch/webhook/recording/%s/' + upload, False),
                ('GET', parking, True),
                ('POST', '/freeswitch/xml?token=%s', True),
                ('GET', '/freeswitch/unknown?a=1&token=%s', False)):
            with self.subTest(method + ' ' + path):
                status, logged = self._request(method, path % self.token)
                self.assertNotIn(self.token, logged)
                self.assertIn('[redacted]', logged)
                self.assertIn('freeswitch', logged)
                if accepted:
                    self.assertNotIn(status, (401, 404), 'The request itself keeps its token.')
        self.assertIn(upload, self._request('PUT', '/freeswitch/webhook/recording/%s/%s' % (self.token, upload))[1])

    def test_a_refused_token_is_masked_too(self):
        wrong = secrets.token_urlsafe(32)
        status, logged = self._request('PUT', '/freeswitch/webhook/recording/%s/a.wav' % wrong)
        self.assertEqual(status, 401)
        self.assertNotIn(wrong, logged)

    def test_every_server_logger_masks_every_form_of_the_line(self):
        address = '/freeswitch/webhook/recording/%s/a.wav' % self.token
        line = 'PUT %s HTTP/1.1' % address
        for name in ('werkzeug', 'odoo.http.server', 'longpolling', 'odoo.tools.misc'):
            access = logging.getLogger(name)
            with self.subTest(name):
                self.assertEqual(len([f for f in access.filters if getattr(f, 'connect_freeswitch_token', False)]), 1)
                with self.assertLogs(name, logging.INFO) as captured:
                    access.info('%s - - "%s" %d', '127.0.0.1', line, 200)
                    access.info(line)
                    access.info('done', extra={'http_request_line': line, 'colored_message': line + ' 200'})
                record = captured.records[-1]
                for text in (*captured.output, record.http_request_line, record.colored_message):
                    self.assertNotIn(self.token, text)
                self.assertIn('/recording/[redacted]/a.wav HTTP/1.1" 200', captured.output[0])

    def test_a_stack_dump_shows_no_token(self):
        thread = threading.current_thread()
        address = 'http://localhost/freeswitch/webhook/recording/%s/a.wav' % self.token
        with patch.object(thread, 'url', address, create=True), \
                self.assertLogs('odoo.tools.misc', logging.INFO) as captured:
            dumpstacks(thread_idents=[thread.ident])
        logged = '\n'.join(captured.output)
        self.assertNotIn(self.token, logged)
        self.assertIn('/freeswitch/webhook/recording/[redacted]/a.wav', logged)

    def test_other_addresses_are_left_alone(self):
        for text in ('GET /web/content/1?token=abc HTTP/1.1', 'GET /freeswitch/webhook/cdr HTTP/1.1',
                     'POST /freeswitch/webhook/parking?event=entered&slot=1 HTTP/1.1'):
            self.assertEqual(hide_token(text), text)
